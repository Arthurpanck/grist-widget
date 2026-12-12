#!/usr/bin/env node
// Use Grist and Metabase as a person does: one browser per test user, driven one gesture at a time.
//
//   node tests/cluster/ui.js <user> start            open the user's browser (stays open between commands)
//   node tests/cluster/ui.js <user> goto <url>
//   node tests/cluster/ui.js <user> click <text>     click what shows this exact text (or css=<selector>)
//   node tests/cluster/ui.js <user> clickxy <x> <y>  click at a position read on a screenshot
//   node tests/cluster/ui.js <user> dblclickxy <x> <y>
//   node tests/cluster/ui.js <user> fill <label or css=selector> <value>
//   node tests/cluster/ui.js <user> type <text>      type at the keyboard focus
//   node tests/cluster/ui.js <user> press <key>      Enter, Escape, Tab, Control+a ...
//   node tests/cluster/ui.js <user> scroll <pixels>
//   node tests/cluster/ui.js <user> text             the visible text of the page
//   node tests/cluster/ui.js <user> shot [name]      a screenshot (1280x800), prints its path
//   node tests/cluster/ui.js <user> stop
//
// Every command ends by printing the address and title of the page.
const { chromium } = require('playwright');
const { spawn } = require('child_process');
const fs = require('fs');
const path = require('path');

const STATE = path.join(__dirname, '..', '.lab-cluster');
const [user, command, ...args] = process.argv.slice(2);
if (!user || !command) {
  console.log(fs.readFileSync(__filename, 'utf8').split('\n').filter(l => l.startsWith('//')).map(l => l.slice(3)).join('\n'));
  process.exit(2);
}
const stateFile = path.join(STATE, `ui-${user}.json`);
const port = 9300 + [...user].reduce((n, c) => (n * 31 + c.charCodeAt(0)) % 600, 7);

async function serve() {
  const browser = await chromium.launch({ args: [`--remote-debugging-port=${port}`, '--lang=fr-FR'] });
  fs.mkdirSync(STATE, { recursive: true });
  fs.writeFileSync(stateFile, JSON.stringify({ port, pid: process.pid }));
  browser.on('disconnected', () => process.exit(0));
  await new Promise(() => {});
}

async function connect() {
  for (let i = 0; i < 40; i++) {
    try {
      return await chromium.connectOverCDP(`http://127.0.0.1:${port}`);
    } catch (e) {
      await new Promise(r => setTimeout(r, 250));
    }
  }
  throw new Error(`no browser for ${user}: run "start" first`);
}

async function main() {
  if (command === '__serve') return serve();
  if (command === 'start') {
    spawn(process.execPath, [__filename, user, '__serve'], { detached: true, stdio: 'ignore' }).unref();
    const browser = await connect();
    const context = browser.contexts()[0] || await browser.newContext();
    const page = context.pages()[0] || await context.newPage();
    await page.setViewportSize({ width: 1280, height: 800 });
    console.log(`browser open for ${user}`);
    return browser.close();
  }
  if (command === 'stop') {
    try { process.kill(JSON.parse(fs.readFileSync(stateFile, 'utf8')).pid); } catch (e) { /* already gone */ }
    return console.log('stopped');
  }
  const browser = await connect();
  const context = browser.contexts()[0];
  const pages = context.pages();
  const page = pages[pages.length - 1];
  await page.setViewportSize({ width: 1280, height: 800 });
  const locate = what => what.startsWith('css=') ? page.locator(what.slice(4)).first()
    : page.getByText(what, { exact: true }).or(page.getByRole('button', { name: what, exact: true }))
      .or(page.getByRole('link', { name: what, exact: true })).or(page.getByPlaceholder(what, { exact: true })).first();
  try {
    if (command === 'goto') await page.goto(args[0], { waitUntil: 'domcontentloaded', timeout: 60000 });
    else if (command === 'click') await locate(args.join(' ')).click({ timeout: 8000 });
    else if (command === 'clickxy') await page.mouse.click(+args[0], +args[1]);
    else if (command === 'dblclickxy') await page.mouse.dblclick(+args[0], +args[1]);
    else if (command === 'fill') {
      const target = args[0].startsWith('css=') ? page.locator(args[0].slice(4)).first()
        : page.getByLabel(args[0]).or(page.getByPlaceholder(args[0])).first();
      await target.fill(args.slice(1).join(' '), { timeout: 8000 });
    } else if (command === 'type') await page.keyboard.type(args.join(' '), { delay: 20 });
    else if (command === 'press') await page.keyboard.press(args[0]);
    else if (command === 'scroll') await page.mouse.wheel(0, +args[0]);
    else if (command === 'text') {
      const text = await page.evaluate(() => document.body.innerText);
      console.log(text.replace(/\n\s*\n+/g, '\n').slice(0, +(args[0] || 5000)));
    } else if (command === 'shot') {
      const dir = path.join(STATE, 'shots');
      fs.mkdirSync(dir, { recursive: true });
      const file = path.join(dir, `${user}-${args[0] || Date.now()}.png`);
      await page.screenshot({ path: file });
      console.log(file);
    } else throw new Error(`unknown command ${command}`);
    if (!['text', 'shot'].includes(command)) await page.waitForTimeout(1200);
  } catch (e) {
    console.log(`ECHEC: ${String(e.message).split('\n')[0]}`);
    process.exitCode = 1;
  }
  const current = context.pages()[context.pages().length - 1];
  console.log(`-> ${current.url().slice(0, 160)} | ${await current.title()}`);
  await browser.close();
}

main().catch(e => { console.log(`ECHEC: ${e.message}`); process.exit(1); });
