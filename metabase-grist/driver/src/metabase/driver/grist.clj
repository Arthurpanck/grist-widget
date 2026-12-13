(ns metabase.driver.grist
  "Metabase driver for Grist documents.

  A Grist document is a SQLite file, so this driver is a thin layer over Metabase's built-in `:sqlite` driver:

  * It never reads the live document. Metabase queries a local *snapshot*, refreshed at most every
    `refresh-seconds`, taken through the Grist REST API (`GET /api/docs/:docId/download`), or rebuilt from the
    records API so that Grist's access rules for the API key's user apply (`respect-access-rules`). Reading the live
    file directly holds SQLite locks that make Grist's own writes fail with `SQLITE_BUSY`.
  * Snapshots live in `MB_GRIST_CACHE_DIR`; those not refreshed for `MB_GRIST_CACHE_MAX_AGE_HOURS` are deleted.
  * Each query opens its own short-lived SQLite connection on the current snapshot, so a refreshed snapshot is seen at
    once (a pooled connection would keep reading the replaced file).
  * The snapshot is not the .grist file itself but an ordinary SQLite database rebuilt from it (`normalize!`): only
    the user's tables and columns, Grist dates (Unix seconds) as dates in each column's time zone, booleans, empty
    references and unusable cells as NULL, references as foreign keys.
  * Sync describes it with Grist's column order, labels and formulas."
  (:require
   [clojure.java.io :as io]
   [clojure.java.jdbc :as jdbc]
   [clojure.string :as str]
   [metabase.driver :as driver]
   [metabase.driver.sql-jdbc.connection :as sql-jdbc.conn]
   [metabase.driver.sql-jdbc.execute :as sql-jdbc.execute]
   [metabase.driver.sql-jdbc.sync :as sql-jdbc.sync]
   [metabase.driver.sqlite]
   [metabase.util.json :as json]
   [metabase.util.log :as log])
  (:import
   (java.io File)
   (java.net URI URLEncoder)
   (java.net.http HttpClient HttpClient$Redirect HttpClient$Version HttpRequest HttpResponse HttpResponse$BodyHandlers)
   (java.nio.charset StandardCharsets)
   (java.nio.file CopyOption Files StandardCopyOption)
   (java.security MessageDigest)
   (java.sql Connection DriverManager PreparedStatement ResultSet ResultSetMetaData Types)
   (java.time Duration Instant ZoneId)
   (java.time.zone ZoneOffsetTransition ZoneRules)))

(set! *warn-on-reflection* true)

(driver/register! :grist, :parent #{:sqlite})

(defmethod driver/display-name :grist [_] "Grist")

(doseq [[feature supported?] {;; sync fields with `describe-table`, FKs with `describe-fks`
                              :describe-fields          false
                              :metadata/key-constraints true
                              ;; a snapshot is read-only
                              :table-privileges         false
                              :uploads                  false
                              :actions                  false
                              :database-routing         false}]
  (defmethod driver/database-supports? [:grist feature] [_driver _feature _db] supported?))

;;; ------------------------------------------------ Snapshots ---------------------------------------------------

(defn- cache-dir
  "Where snapshots are written. Must be readable by Metabase (see `MB_READABLE_PATHS`)."
  ^File []
  (doto (io/file (or (System/getenv "MB_GRIST_CACHE_DIR")
                     (str (System/getProperty "java.io.tmpdir") "/metabase-grist")))
    (.mkdirs)))

(defn- sha256 ^String [^String s]
  (let [digest (.digest (MessageDigest/getInstance "SHA-256") (.getBytes s StandardCharsets/UTF_8))]
    (apply str (map #(format "%02x" (bit-and % 0xff)) (take 12 digest)))))

(defn- allowed-grist-urls
  "The Grist servers this Metabase may talk to, from MB_GRIST_ALLOWED_URLS (comma-separated), or nil for any.
  The API key stored with a database is sent to its Grist URL, and a Metabase administrator can edit that URL:
  without this list an administrator could have the key sent to a server of their own."
  []
  (some->> (System/getenv "MB_GRIST_ALLOWED_URLS")
           (#(str/split % #","))
           (map #(str/replace (str/trim %) #"/+$" ""))
           (remove str/blank?)
           seq
           set))

(defn- source
  "The document `details` describe: `{:kind :api|:rows|:records, :url ..., :doc-id ..., :api-key ...}`."
  [{:keys [grist-url doc-id api-key respect-access-rules skip-attachments]}]
  (when (str/blank? grist-url)
    (throw (ex-info "Indiquez l'URL du serveur Grist." {:status-code 400})))
  (when (str/blank? doc-id)
    (throw (ex-info "Indiquez l'identifiant du document Grist." {:status-code 400})))
  (let [url (str/replace (str/trim grist-url) #"/+$" "")]
    (when-let [allowed (allowed-grist-urls)]
      (when-not (contains? allowed url)
        (throw (ex-info (str "Ce serveur Grist n'est pas autorisé pour ce Metabase (MB_GRIST_ALLOWED_URLS) : " url)
                        {:status-code 400}))))
    {:kind    (cond
                (contains? #{true "true"} respect-access-rules) :records
                (contains? #{true "true"} skip-attachments)     :rows
                :else                                           :api)
     :url     url
     :doc-id  (str/trim doc-id)
     :api-key (some-> api-key str/trim not-empty)}))

(defn- snapshot-file
  "One snapshot per document, mode *and API key*: two Metabase databases on the same document with different keys (so
  possibly different Grist rights) must never share a snapshot."
  ^File [src]
  (io/file (cache-dir) (str "grist-" (sha256 (pr-str src)) ".grist")))

(defn- sqlite-file? [^File f]
  (and (.isFile f)
       (with-open [in (io/input-stream f)]
         (let [header (byte-array 16)]
           (and (= 16 (.read in header))
                (= "SQLite format 3" (String. header 0 15 StandardCharsets/US_ASCII)))))))

(def ^:private ^HttpClient http-client
  (delay (-> (HttpClient/newBuilder)
             ;; Grist (Node) refuses the h2c upgrade Java tries by default on http:// URLs
             (.version HttpClient$Version/HTTP_1_1)
             (.connectTimeout (Duration/ofSeconds 10))
             (.followRedirects HttpClient$Redirect/NORMAL)
             (.build))))

(defn- grist-request ^HttpRequest [{:keys [url doc-id api-key]} ^String path]
  (.build (cond-> (-> (HttpRequest/newBuilder (URI. (str url "/api/docs/" (URLEncoder/encode ^String doc-id "UTF-8")
                                                         path)))
                      (.timeout (Duration/ofMinutes 5))
                      (.GET))
            api-key (.header "Authorization" (str "Bearer " api-key)))))

(defn- grist-error [status doc-id body]
  (ex-info (format "Grist a répondu %d pour le document %s : %s" status doc-id
                   (subs (str body) 0 (min 300 (count (str body)))))
           {:status-code 400, :grist-status status}))

(defn- download!
  "Grist's copy of the document, without its history; with `template?`, without its rows nor its attached files."
  [{:keys [doc-id] :as src} ^File dest template?]
  (let [^HttpResponse response (.send ^HttpClient @http-client
                                      (grist-request src (str "/download?nohistory=true&template=" (boolean template?)))
                                      (HttpResponse$BodyHandlers/ofFile (.toPath dest)))]
    (when-not (= 200 (.statusCode response))
      (let [body (try (slurp dest) (catch Exception _ ""))]
        (.delete dest)
        (throw (grist-error (.statusCode response) doc-id body))))))

;;; Snapshot rebuilt from the records API: Grist applies the access rules of the API key's user to tables, columns and
;;; rows, so the snapshot holds exactly what that user sees in Grist (and nothing of Grist's metadata or history).

(defn- api-json
  "GET `path` of the document as decoded JSON (string keys), or nil when Grist's access rules hide it (403)."
  [{:keys [doc-id] :as src} path]
  (let [^HttpResponse response (.send ^HttpClient @http-client (grist-request src path)
                                      (HttpResponse$BodyHandlers/ofString StandardCharsets/UTF_8))
        status (.statusCode response)]
    (cond
      (= 200 status) (json/decode (.body response))
      (and (= 403 status) (not= path "/tables")) nil
      :else (throw (grist-error status doc-id (.body response))))))

(defn- sql-type [^String grist-type]
  (case (first (str/split grist-type #":" 2))
    "Date"            "DATE"
    "DateTime"        "TIMESTAMP"
    ("Int" "Ref" "Id") "INTEGER"
    "Numeric"         "NUMERIC"
    "Bool"            "BOOLEAN"
    "Any"             "BLOB"
    "TEXT"))

(defn- cell-value
  "A records API value as stored in a .grist file: lists (`[\"L\", ...]`) as JSON, booleans as 0/1, and errors or
  censored cells (`[\"E\", ...]`, `[\"C\"]`) as NULL."
  [v]
  (cond
    (boolean? v)    (if v 1 0)
    (sequential? v) (when (= "L" (first v)) (json/encode (vec (rest v))))
    (map? v)        (json/encode v)
    :else           v))

(defn- quote-id ^String [^String id]
  (str "\"" (str/replace id "\"" "\"\"") "\""))

(defn- build-from-records! [src ^File dest]
  (let [tables (get (api-json src "/tables") "tables")]
    (with-open [conn (DriverManager/getConnection (str "jdbc:sqlite:" (.getAbsolutePath dest)))]
      (.setAutoCommit conn false)
      (with-open [stmt (.createStatement conn)]
        (.executeUpdate stmt "CREATE TABLE _grist_Tables (id INTEGER PRIMARY KEY, tableId TEXT)")
        (.executeUpdate stmt (str "CREATE TABLE _grist_Tables_column (id INTEGER PRIMARY KEY, parentId INTEGER,"
                                  " parentPos NUMERIC, colId TEXT, type TEXT, label TEXT, isFormula INTEGER,"
                                  " formula TEXT, description TEXT, visibleCol INTEGER)")))
      (doseq [[table-pos table] (map-indexed vector tables)
              :let [table-id ^String (get table "id")
                    path     (str "/tables/" (URLEncoder/encode table-id "UTF-8"))
                    columns  (some-> (api-json src (str path "/columns")) (get "columns"))
                    records  (when columns (some-> (api-json src (str path "/records")) (get "records")))]
              ;; a table the user cannot read is left out entirely, and so is a summary table
              :when (and (some? records)
                         (not-any? #(= "table.getSummarySourceGroup(rec)" (get-in % ["fields" "formula"])) columns))
              :let [seen    (into #{} (mapcat #(keys (get % "fields"))) records)
                    ;; only columns the records actually carry: a column hidden by an access rule never appears
                    columns (cond->> columns (seq records) (filter #(contains? seen (get % "id"))))
                    col-ids (mapv #(get % "id") columns)]]
        (with-open [stmt (.createStatement conn)]
          (.executeUpdate stmt (str "CREATE TABLE " (quote-id table-id) " (id INTEGER PRIMARY KEY"
                                    (apply str (for [c columns]
                                                 (str ", " (quote-id (get c "id")) " "
                                                      (sql-type (get-in c ["fields" "type"])))))
                                    ")")))
        (with-open [^PreparedStatement ps (.prepareStatement conn "INSERT INTO _grist_Tables VALUES (?, ?)")]
          (.setObject ps 1 (inc table-pos))
          (.setObject ps 2 table-id)
          (.executeUpdate ps))
        (with-open [^PreparedStatement ps (.prepareStatement
                                           conn "INSERT INTO _grist_Tables_column VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")]
          (doseq [[i c] (map-indexed vector columns)
                  :let [f (get c "fields")]]
            (doseq [[j v] (map-indexed vector [(get f "colRef") (inc table-pos) i (get c "id") (get f "type")
                                               (get f "label") (if (get f "isFormula") 1 0) (get f "formula")
                                               (get f "description") (get f "visibleCol")])]
              (.setObject ps (inc j) v))
            (.executeUpdate ps)))
        (with-open [^PreparedStatement ps (.prepareStatement
                                           conn (str "INSERT INTO " (quote-id table-id) " VALUES (?"
                                                     (apply str (repeat (count col-ids) ", ?")) ")"))]
          (doseq [r records]
            (.setObject ps 1 (get r "id"))
            (doseq [[j col-id] (map-indexed vector col-ids)]
              (.setObject ps (+ 2 j) (cell-value (get-in r ["fields" col-id]))))
            (.addBatch ps))
          (.executeBatch ps)))
      (.commit conn))))

;;; The document without its attached files. Attached files are stored inside the .grist file and Metabase has no use
;;; for them, but Grist has no download that leaves only them out. So: Grist's copy without rows (a few hundred kB:
;;; the exact schema and all of Grist's metadata, no file), then the rows of each table read by pages through Grist's
;;; SQL endpoint, which returns the values exactly as the file stores them. The result is the file Grist would have
;;; sent, minus the files. The price: Grist has to open the document (it usually is open: a refresh follows an edit).

(def ^:private rows-page-size 20000)

(defn- sql-rows
  "The rows `sql` selects, as maps of raw SQLite values, or `:slow` when Grist interrupted the statement (it allows
  each one second)."
  [{:keys [doc-id] :as src} ^String sql]
  (let [^HttpResponse response (.send ^HttpClient @http-client
                                      (grist-request src (str "/sql?q=" (URLEncoder/encode sql "UTF-8")))
                                      (HttpResponse$BodyHandlers/ofString StandardCharsets/UTF_8))
        status (.statusCode response)]
    (cond
      (= 200 status)                                              (mapv #(get % "fields")
                                                                        (get (json/decode (.body response)) "records"))
      (and (= 400 status) (str/includes? (.body response) "interrupt")) :slow
      :else                                                       (throw (grist-error status doc-id (.body response))))))

(defn- raw-value
  "A value of the SQL endpoint as SQLite stores it: a blob comes as `{\"type\": \"Buffer\", \"data\": [...]}`."
  [v]
  (cond
    (map? v)                (byte-array (map unchecked-byte (get v "data")))
    (instance? BigInteger v) (.doubleValue ^BigInteger v)
    (instance? BigDecimal v) (.doubleValue ^BigDecimal v)
    :else                   v))

(defn- build-without-attachments! [src ^File dest]
  (download! src dest true)
  (when-not (sqlite-file? dest)
    (throw (ex-info "La réponse de Grist n'est pas un document SQLite." {:status-code 400})))
  (with-open [conn (DriverManager/getConnection (str "jdbc:sqlite:" (.getAbsolutePath dest)))]
    (.setAutoCommit conn false)
    (let [present (into #{} (map :name) (jdbc/query {:connection conn}
                                                    ["SELECT name FROM sqlite_master WHERE type = 'table'"]))]
      (doseq [{table :t} (jdbc/query {:connection conn} ["SELECT tableId AS t FROM _grist_Tables ORDER BY id"])
              :when (and (not (str/blank? table)) (contains? present table))
              :let [cols (mapv :name (jdbc/query {:connection conn} [(str "PRAGMA table_info(" (quote-id table) ")")]))]]
        (with-open [^PreparedStatement ps (.prepareStatement
                                           conn (str "INSERT INTO " (quote-id table)
                                                     " (" (str/join ", " (map quote-id cols)) ") VALUES ("
                                                     (str/join ", " (repeat (count cols) "?")) ")"))]
          ;; pages by row id: a row added or removed meanwhile neither repeats nor shifts the next page
          (loop [after 0, size rows-page-size]
            (let [rows (sql-rows src (str "SELECT * FROM " (quote-id table) " WHERE id > " after
                                          " ORDER BY id LIMIT " size))]
              (cond
                (= :slow rows) (if (> size 500)
                                 (recur after (quot size 4))
                                 (throw (ex-info (str "Grist met trop de temps à lire la table " table ".")
                                                 {:status-code 400})))
                (seq rows)     (do (doseq [row rows]
                                     (doseq [[i col] (map-indexed vector cols)]
                                       (.setObject ps (int (inc i)) (raw-value (get row col))))
                                     (.addBatch ps))
                                   (.executeBatch ps)
                                   (when (= (count rows) size)
                                     (recur (long (get (peek rows) "id")) size)))))))))
    (.commit conn)))

;;; A clean copy for Metabase. A .grist file is Grist's working storage, not a database meant to be queried: dates are
;;; Unix seconds, an empty reference is 0, a cell may hold text in a numeric column or a pickled Python error, and the
;;; user's tables sit among Grist's own. The snapshot Metabase reads is rebuilt from it as an ordinary SQLite
;;; database: the user's tables only, with real dates, booleans, NULLs and foreign keys.

(defn- q [^Connection conn ^String sql]
  (jdbc/query {:connection conn} [sql]))

(defn- utc-offset-sql
  "SQL giving the UTC offset (seconds) of time zone `zone` at the Unix time `expr`, for times between `lo` and `hi`:
  SQLite only knows the server's own time zone."
  [^String zone lo hi ^String expr]
  (try
    (let [^ZoneRules rules (.getRules (ZoneId/of zone))
          hi        (long (Math/ceil (double hi)))
          offset-at (fn [^Instant at] (.getTotalSeconds (.getOffset rules at)))]
      (loop [^Instant at (Instant/ofEpochSecond (long (Math/floor (double lo))))
             branches    []]
        (let [^ZoneOffsetTransition transition (.nextTransition rules at)]
          (if (and transition (<= (.toEpochSecond transition) hi) (< (count branches) 500))
            (recur (.getInstant transition) (conj branches [(.toEpochSecond transition) (offset-at at)]))
            (if (empty? branches)
              (str (offset-at at))
              (str "CASE"
                   (apply str (for [[until offset] branches] (str " WHEN " expr " < " until " THEN " offset)))
                   " ELSE " (offset-at at) " END"))))))
    (catch Exception _ "0")))

(defn- column-plan
  "How a Grist column is copied: `{:sql-type ..., :expr ..., :references ...}`, or nil when it is left out.
  `expr` reads the raw table under the alias `s`."
  [^Connection conn {:keys [table col type visible]} {:keys [doc-zone published columns-by-id]}]
  (let [[kind arg] (str/split (str type) #":" 2)
        c          (str "s." (quote-id col))
        from       (str " FROM raw." (quote-id table) " s")
        number?    (str "typeof(" c ") IN ('integer', 'real')")
        as-text    (str "CASE WHEN typeof(" c ") IN ('null', 'blob') THEN NULL ELSE CAST(" c " AS TEXT) END")
        as-number  (str "CASE WHEN " number? " THEN " c " END")
        items      (fn [item-sql]
                     (str "CASE WHEN typeof(" c ") = 'text' AND json_valid(" c ") THEN (" item-sql ") END"))]
    (case kind
      ("Text" "Choice") {:sql-type "TEXT", :expr as-text}
      "Numeric"         {:sql-type "REAL", :expr as-number}
      "Int"             {:sql-type "INTEGER", :expr as-number}
      "Bool"            {:sql-type "BOOLEAN", :expr (str "CASE WHEN " number? " THEN " c " != 0 END")}
      ;; midnight UTC of the day
      "Date"            {:sql-type "DATE", :expr (str "CASE WHEN " number? " THEN date(" c ", 'unixepoch') END")}
      ;; wall-clock time in the column's own time zone, as Grist shows it
      "DateTime"        (let [{:keys [lo hi]} (first (q conn (str "SELECT min(" c ") AS lo, max(" c ") AS hi" from
                                                                  " WHERE " number?)))
                              zone   (or (not-empty arg) (not-empty doc-zone) "UTC")
                              offset (if lo (utc-offset-sql zone lo hi c) "0")]
                          {:sql-type "DATETIME"
                           :expr     (str "CASE WHEN " number? " THEN datetime(" c " + (" offset "), 'unixepoch') END")})
      ;; an empty reference is 0 in Grist
      "Ref"             (cond-> {:sql-type "INTEGER"
                                 :expr     (str "CASE WHEN typeof(" c ") = 'integer' AND " c " > 0 THEN " c " END")}
                          (contains? published arg) (assoc :references arg))
      ;; lists are JSON arrays: shown as "a, b", references by the column Grist shows for them
      "ChoiceList"      {:sql-type "TEXT"
                         :expr     (items (str "SELECT group_concat(j.value, ', ') FROM json_each(" c ") j"))}
      "RefList"         (let [shown (get columns-by-id visible)]
                          {:sql-type "TEXT"
                           :expr     (items
                                      (if (and shown (= arg (:table shown))
                                               (contains? #{"Text" "Choice" "Numeric" "Int"} (:type shown)))
                                        (str "SELECT group_concat(CAST(p." (quote-id (:col shown)) " AS TEXT), ', ')"
                                             " FROM json_each(" c ") j JOIN raw." (quote-id arg) " p ON p.id = j.value")
                                        (str "SELECT group_concat(j.value, ', ') FROM json_each(" c ") j")))})
      "Attachments"     nil
      ;; "Any" is what Grist gives a formula column by default: a number column when it only holds numbers
      "Any"             (let [{:keys [numbers texts]}
                              (first (q conn (str "SELECT sum(" number? ") AS numbers,"
                                                  " sum(typeof(" c ") = 'text' AND " c " != '') AS texts" from)))]
                          (if (and (pos? (or numbers 0)) (zero? (or texts 0)))
                            {:sql-type "REAL", :expr as-number}
                            {:sql-type "TEXT", :expr as-text}))
      {:sql-type "TEXT", :expr as-text})))

(def ^:private metadata-ddl
  ["CREATE TABLE _grist_Tables (id INTEGER PRIMARY KEY, tableId TEXT)"
   (str "CREATE TABLE _grist_Tables_column (id INTEGER PRIMARY KEY, parentId INTEGER, parentPos NUMERIC, colId TEXT,"
        " type TEXT, label TEXT, isFormula INTEGER, formula TEXT, description TEXT)")])

(defn- hidden-table?
  "Grist's own tables kept in a document's table list: imports in progress, the document tour."
  [^String table-id]
  (or (str/blank? table-id)
      (str/starts-with? table-id "GristHidden_")
      (contains? #{"GristDocTour" "GristDocTutorial"} table-id)))

(defn- untouched-table?
  "The empty table Grist puts in every new document, left as it was: no row, and no column given a type or a formula."
  [^Connection conn ^String table columns]
  (and (every? #(and (= "Any" (:type %)) (str/blank? (:formula %))) columns)
       (zero? (:n (first (q conn (str "SELECT count(*) AS n FROM raw." (quote-id table))))))))

(defn- normalize!
  "Write to `clean` the database Metabase will read, from the raw Grist document `raw`."
  [^File raw ^File clean]
  (with-open [conn (DriverManager/getConnection (str "jdbc:sqlite:" (.getAbsolutePath clean)))]
    (with-open [stmt (.createStatement conn)]
      (.execute stmt "PRAGMA journal_mode = OFF")
      (.execute stmt "PRAGMA synchronous = OFF")
      (.execute stmt (str "ATTACH DATABASE '" (str/replace (.getAbsolutePath raw) "'" "''") "' AS raw")))
    (let [meta-cols  (memoize
                      (fn [table] (into #{} (map :name) (q conn (str "PRAGMA raw.table_info('" table "')")))))
          optional   (fn [available col fallback] (if (contains? available col) (str "c." col) fallback))
          raw-tables (into #{} (map :name) (q conn "SELECT name FROM raw.sqlite_master WHERE type = 'table'"))
          tcols      (meta-cols "_grist_Tables")
          ccols      (meta-cols "_grist_Tables_column")
          doc-zone   (when (contains? raw-tables "_grist_DocInfo")
                       (:timezone (first (q conn "SELECT timezone FROM raw._grist_DocInfo"))))
          tables     (for [{:keys [id table_id summary]}
                           (q conn (str "SELECT c.id AS id, c.tableId AS table_id, "
                                        (optional tcols "summarySourceTable" "0") " AS summary"
                                        " FROM raw._grist_Tables c ORDER BY c.id"))
                           ;; a summary table repeats, grouped, the rows of another table
                           :when (and (not (hidden-table? table_id))
                                      (contains? #{nil 0} summary)
                                      (contains? raw-tables table_id))]
                       {:id id, :table table_id})
          table-of   (into {} (map (juxt :id :table)) tables)
          columns    (for [{:keys [parent col] :as column}
                           (q conn (str "SELECT c.id AS id, c.parentId AS parent, c.parentPos AS pos, c.colId AS col,"
                                        " c.type AS type, c.label AS label, c.isFormula AS is_formula,"
                                        " c.formula AS formula, " (optional ccols "description" "NULL") " AS description, "
                                        (optional ccols "visibleCol" "0") " AS visible"
                                        " FROM raw._grist_Tables_column c ORDER BY c.parentId, c.parentPos, c.id"))
                           :let [table (table-of parent)]
                           :when (and table
                                      (not (str/blank? col))
                                      (not (str/starts-with? col "gristHelper_"))
                                      (not (contains? #{"ManualSortPos" "PositionNumber"} (:type column)))
                                      (contains? (meta-cols table) col))]
                       (assoc column :table table))
          untouched  (into #{} (for [{:keys [table]} tables
                                     :when (untouched-table? conn table (filter #(= table (:table %)) columns))]
                                 table))
          tables     (remove #(contains? untouched (:table %)) tables)
          columns    (remove #(contains? untouched (:table %)) columns)
          context    {:doc-zone      doc-zone
                      :published     (set (map :table tables))
                      :columns-by-id (into {} (map (juxt :id #(select-keys % [:table :col :type]))) columns)}
          planned    (for [column columns
                           :let [plan (column-plan conn column context)]
                           :when plan]
                       (merge column plan))]
      (.setAutoCommit conn false)
      (with-open [stmt (.createStatement conn)]
        (doseq [ddl metadata-ddl]
          (.executeUpdate stmt ddl))
        (doseq [{:keys [id table]} tables
                :let [cols (filter #(= table (:table %)) planned)]]
          (.executeUpdate stmt (str "CREATE TABLE " (quote-id table) " (id INTEGER PRIMARY KEY"
                                    (apply str (for [{:keys [col sql-type references]} cols]
                                                 (str ", " (quote-id col) " " sql-type
                                                      (when references
                                                        (str " REFERENCES " (quote-id references) " (id)")))))
                                    ")"))
          (.executeUpdate stmt (str "INSERT INTO " (quote-id table) " SELECT s.id"
                                    (apply str (for [{:keys [expr]} cols] (str ", " expr)))
                                    " FROM raw." (quote-id table) " s"))
          (with-open [^PreparedStatement ps (.prepareStatement conn "INSERT INTO _grist_Tables VALUES (?, ?)")]
            (.setObject ps 1 id)
            (.setObject ps 2 table)
            (.executeUpdate ps))))
      (with-open [^PreparedStatement ps (.prepareStatement
                                         conn "INSERT INTO _grist_Tables_column VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)")]
        (doseq [{:keys [id parent pos col type label is_formula formula description]} planned]
          (doseq [[i v] (map-indexed vector [id parent pos col type label is_formula formula description])]
            (.setObject ps (inc (int i)) v))
          (.addBatch ps))
        (.executeBatch ps))
      (.commit conn)
      (.setAutoCommit conn true))
    (with-open [stmt (.createStatement conn)]
      (.execute stmt "DETACH DATABASE raw"))))

(defonce ^:private refreshed-at (atom {}))

;; snapshot path -> {:version <Grist's updatedAt when the snapshot was downloaded>, :at <download time, ms>}
(defonce ^:private downloads (atom {}))

(def ^:private max-unchecked-age-ms
  "A snapshot is downloaded again after an hour even when Grist says the document has not changed."
  3600000)

(defn- document-version
  "Grist's last-modified time of the document (it follows an edit within about 30 seconds), or nil when unknown.
  One light call that does not make Grist open the document."
  [src]
  (try
    (not-empty (get (api-json src "") "updatedAt"))
    (catch Throwable _ nil)))

(def ^:private empty-snapshot-name "grist-hold-empty.grist")

(defonce ^:private purged-at (atom 0))

(defn- purge-stale-snapshots!
  "At most once an hour, delete the snapshots (and abandoned partial downloads) not refreshed for
  `MB_GRIST_CACHE_MAX_AGE_HOURS` hours (default 24): databases removed from Metabase, rotated API keys, documents
  nobody queries any more. A snapshot that is still needed is simply downloaded again at the next query."
  []
  (let [now (System/currentTimeMillis)
        last-purge @purged-at]
    (when (and (> (- now last-purge) 3600000)
               (compare-and-set! purged-at last-purge now))
      (let [hours  (or (some-> (System/getenv "MB_GRIST_CACHE_MAX_AGE_HOURS") str/trim not-empty parse-long) 24)
            cutoff (- now (* 3600000 (max 1 hours)))]
        (doseq [^File f (.listFiles (cache-dir))
                :when (and (.isFile f)
                           (str/starts-with? (.getName f) "grist-")
                           (not= (.getName f) empty-snapshot-name)
                           (< (.lastModified f) cutoff)
                           (< (get @refreshed-at (.getPath f) 0) cutoff))]
          (when (.delete f)
            (swap! refreshed-at dissoc (.getPath f))
            (swap! downloads dissoc (.getPath f))
            (log/infof "Grist snapshot purged: %s" (.getPath f))))))))

(defn- fetch-snapshot! [src ^File target]
  (let [raw (File/createTempFile "grist-" ".raw.part" (cache-dir))
        tmp (File/createTempFile "grist-" ".part" (cache-dir))]
    (try
      (case (:kind src)
        :api     (download! src raw false)
        :rows    (try
                   (build-without-attachments! src raw)
                   (catch Throwable e
                     ;; access refused or document gone: let it fail. Anything else (a Grist without the SQL
                     ;; endpoint, a table too slow to read): the whole file, attached files included.
                     (when (#{401 403 404} (:grist-status (ex-data e)))
                       (throw e))
                     (log/warnf e "Grist document %s could not be read without its attached files, downloading it whole"
                                (:doc-id src))
                     (download! src raw false)))
        :records (do (.delete raw) (build-from-records! src raw)))
      (when-not (sqlite-file? raw)
        (throw (ex-info "La réponse de Grist n'est pas un document SQLite." {:status-code 400})))
      (.delete tmp)
      (normalize! raw tmp)
      ;; atomic: queries running on the previous snapshot keep reading it until they close their connection
      (Files/move (.toPath tmp) (.toPath target)
                  (into-array CopyOption [StandardCopyOption/REPLACE_EXISTING StandardCopyOption/ATOMIC_MOVE]))
      (finally
        (.delete raw)
        (.delete tmp)))))

(defn- held?
  "A database created with `hold` shows an empty document. Metabase opens a new database to the \"All Users\"
  group; the sync service creates databases on hold, closes them, and only then releases them."
  [details]
  (contains? #{true "true"} (:hold details)))

(defn- empty-snapshot!
  "Path of a document without any table, served while a database is on hold."
  ^String []
  (let [f (io/file (cache-dir) empty-snapshot-name)]
    (locking empty-snapshot-name
      (when-not (sqlite-file? f)
        (.delete f)
        (with-open [conn (DriverManager/getConnection (str "jdbc:sqlite:" (.getAbsolutePath f)))
                    stmt (.createStatement conn)]
          (doseq [ddl metadata-ddl]
            (.executeUpdate stmt ddl)))))
    (.getPath f)))

(defn- ensure-snapshot!
  "Path of an up-to-date snapshot of the document `details` describe. A snapshot older than `refresh-seconds` is
  checked against Grist and downloaded again only when the document has changed since. If a refresh fails while a
  previous snapshot exists, keeps serving the previous one."
  ^String [details]
  (let [src     (source details)
        target  (snapshot-file src)
        ttl-ms  (* 1000 (max 0 (or (some-> (:refresh-seconds details) str str/trim not-empty parse-long) 30)))
        k       (.getPath target)
        fresh?  #(and (.exists target)
                      (< (- (System/currentTimeMillis) (get @refreshed-at k 0)) ttl-ms))]
    (when-not (fresh?)
      (locking (.intern k)
        (when-not (fresh?)
          (try
            (let [version (document-version src)
                  now     (System/currentTimeMillis)
                  last    (get @downloads k)]
              ;; with access rules applied, what the account sees can change without the document changing
              (if (and version last (.exists target) (contains? #{:api :rows} (:kind src))
                       (= version (:version last))
                       (< (- now (:at last)) max-unchecked-age-ms))
                (swap! refreshed-at assoc k now)
                (do (fetch-snapshot! src target)
                    (swap! downloads assoc k {:version version, :at now})
                    (swap! refreshed-at assoc k (System/currentTimeMillis))
                    (log/infof "Grist snapshot refreshed: %s -> %s" (:doc-id src) k)
                    (try (purge-stale-snapshots!)
                         (catch Throwable e (log/warn e "Grist snapshot purge failed"))))))
            (catch Throwable e
              (cond
                ;; access revoked or key invalid: fail closed, never keep serving data the key may no longer see
                (#{401 403 404} (:grist-status (ex-data e)))
                (do (.delete target)
                    (swap! refreshed-at dissoc k)
                    (swap! downloads dissoc k)
                    (throw e))

                ;; Grist unreachable or failing: keep serving the previous snapshot
                (.exists target)
                (log/warnf e "Grist snapshot refresh failed, serving the previous one: %s" k)

                :else (throw e)))))))
    k))

;;; ------------------------------------------------ Connections -------------------------------------------------

(defmethod driver/validate-db-details! :grist
  [_driver details]
  (source details)
  nil)

(defmethod driver/connection-hosts :grist
  [_driver {:keys [grist-url]}]
  (if-let [host (some-> grist-url str/trim not-empty URI. .getHost)]
    [host]
    []))

(defmethod driver/connection-parameter-hosts :grist
  [_driver _details]
  [])

(defmethod sql-jdbc.conn/connection-details->spec :grist
  [_driver details]
  ;; The SQLite driver's spec, on the snapshot, read-only, with its protections (no ATTACH, no extensions).
  ((get-method sql-jdbc.conn/connection-details->spec :sqlite)
   :sqlite
   (-> details
       (dissoc :grist-url :doc-id :api-key :refresh-seconds :respect-access-rules :skip-attachments :hold :managed-by
               :key-id)
       (assoc :db (if (held? details) (empty-snapshot!) (ensure-snapshot! details))
              :read-only? true))))

(defmethod driver/can-connect? :grist
  [driver details]
  ;; on hold too, check that Grist lets this key read the document
  (when (held? details)
    (ensure-snapshot! details))
  (sql-jdbc.conn/can-connect-with-spec? (sql-jdbc.conn/connection-details->spec driver details)))

(defn- database-details [db-or-id]
  (:details (if (integer? db-or-id)
              ((requiring-resolve 'metabase.driver.util/lib-database) db-or-id)
              db-or-id)))

(defmethod sql-jdbc.execute/do-with-connection-with-options :grist
  [driver db-or-id-or-spec options f]
  ;; A new connection on the latest snapshot for each call, instead of a pooled one that would keep reading the
  ;; snapshot it was opened on. Opening a SQLite file takes about a millisecond.
  (let [spec (if (and (not (:connection db-or-id-or-spec))
                      (or (integer? db-or-id-or-spec) (:lib/type db-or-id-or-spec)))
               (sql-jdbc.conn/connection-details->spec driver (database-details db-or-id-or-spec))
               db-or-id-or-spec)]
    ((get-method sql-jdbc.execute/do-with-connection-with-options :sqlite) driver spec options f)))

;;; -------------------------------------------------- Sync ------------------------------------------------------

;; The snapshot is an ordinary SQLite database (see `normalize!`), described here from the two metadata tables kept in
;; it rather than from SQLite's schema alone: Grist's column order, labels, formulas and choices are only there.

(defn- query [driver database sql]
  (sql-jdbc.execute/do-with-connection-with-options
   driver database nil
   (fn [^Connection conn]
     (jdbc/query {:connection conn} [sql]))))

(defn- grist-columns
  "Grist's description of every published column, in the order Grist shows them."
  [driver database]
  (query driver database
         (str "SELECT t.tableId AS table_id, c.colId AS col_id, c.type AS type, c.label AS label,"
              " c.isFormula AS is_formula, c.formula AS formula, c.description AS description"
              " FROM _grist_Tables_column c JOIN _grist_Tables t ON t.id = c.parentId"
              " ORDER BY t.tableId, c.parentPos, c.id")))

(defmethod driver/describe-database* :grist
  [driver database]
  ;; A schema sync starts here. Ask Grist now whether the document changed, whatever the snapshot's age: a table
  ;; or column added a moment ago must not be missed because the snapshot was checked just before.
  (try
    (let [details (database-details database)]
      (when-not (held? details)
        (swap! refreshed-at dissoc (.getPath (snapshot-file (source details))))))
    (catch Throwable _ nil))
  {:tables (set (for [{:keys [table_id]} (query driver database "SELECT tableId AS table_id FROM _grist_Tables")]
                  {:name table_id, :schema nil, :description nil}))})

(def ^:private sql-type->base-type
  {"TEXT" :type/Text, "REAL" :type/Float, "INTEGER" :type/Integer, "BOOLEAN" :type/Boolean
   "DATE" :type/Date, "DATETIME" :type/DateTime})

(defn- field-comment [{:keys [label col_id is_formula formula description]}]
  (some->> [(when (and (not (str/blank? label)) (not= label col_id)) label)
            (not-empty description)
            (when (and (= 1 is_formula) (not (str/blank? formula))) (str "Formule : " formula))]
           (remove str/blank?)
           seq
           (str/join " — ")))

(defmethod driver/describe-table :grist
  [driver database {table-name :name}]
  (let [sql-types (into {} (map (juxt :name #(str/upper-case (str (:type %)))))
                        (query driver database (str "PRAGMA table_info(" (quote-id table-name) ")")))
        cols      (filter #(and (= table-name (:table_id %)) (contains? sql-types (:col_id %)))
                          (grist-columns driver database))]
    {:name   table-name
     :schema nil
     :fields (set (cons {:name "id", :database-type "INTEGER", :base-type :type/Integer, :pk? true
                         :semantic-type :type/PK, :database-position 0}
                        (map-indexed
                         (fn [i {:keys [col_id type] :as col}]
                           (let [sql-type (get sql-types col_id)]
                             (merge {:name              col_id
                                     :database-type     sql-type
                                     :base-type         (get sql-type->base-type sql-type :type/Text)
                                     :database-position (inc i)}
                                    (when (= "Choice" type)
                                      {:semantic-type :type/Category})
                                    (when-let [comment (field-comment col)]
                                      {:field-comment comment}))))
                         cols)))}))

(defmethod driver/describe-table-indexes :grist [_driver _database _table] nil)

(defmethod driver/describe-fks :grist
  [driver database & {:keys [table-names]}]
  (let [wanted  (some-> table-names set)
        columns (grist-columns driver database)
        tables  (set (map :table_id columns))]
    (for [{:keys [table_id col_id type]} columns
          :when (and (str/starts-with? type "Ref:")
                     (contains? tables (subs type 4))
                     (or (nil? wanted) (contains? wanted table_id)))]
      {:fk-table-name  table_id, :fk-table-schema nil, :fk-column-name col_id
       :pk-table-name  (subs type 4), :pk-table-schema nil, :pk-column-name "id"})))

(defmethod sql-jdbc.sync/active-tables :grist
  [& args]
  (apply sql-jdbc.sync/post-filtered-active-tables args))

;;; --------------------------------------------- Reading results ------------------------------------------------

;; SQLite has no boolean type: a BOOLEAN column holds 0 or 1, and Metabase would show these numbers.
(defmethod sql-jdbc.execute/read-column-thunk [:grist Types/BOOLEAN]
  [_driver ^ResultSet rs ^ResultSetMetaData _rsmeta ^Integer i]
  (fn []
    (let [v (.getObject rs i)]
      (if (number? v)
        (not (zero? (long v)))
        v))))
