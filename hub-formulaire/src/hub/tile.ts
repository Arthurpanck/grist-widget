/**
 * Tuile d'un bouton : bandeau au vert du bouton « Envoyer » des formulaires, avec l'icône de la
 * destination, et texte en dessous. Même rendu, et même taille, dans l'éditeur (Button.ts) et en
 * lecture (ButtonRenderer, dans FormRenderer.ts).
 *
 * Sur un écran étroit (téléphone), la tuile en lecture devient une ligne sur toute la largeur : icône
 * à gauche, texte à droite, comme une entrée de liste, facile à toucher du doigt.
 */
import { DESTINATIONS } from "app/client/hub/destinations";
import { mediaXSmall, theme, vars } from "app/client/ui2018/cssVars";

import { dom, DomContents, DomElementArg, makeTestId, styled } from "grainjs";

import type { FormLayoutNode } from "app/client/components/FormRenderer";
import type { HubContext } from "app/client/hub/HubContext";

const testId = makeTestId("test-hub-");

/** Texte de la tuile : le libellé et la description en lecture ; l'éditeur fournit les siens. */
interface TileText {
  label: DomContents;
  description: DomContents;
}

/**
 * Tuile de l'éditeur.
 */
export function buttonTile(button: FormLayoutNode, text: TileText, ...args: DomElementArg[]) {
  return cssTile(buildTileContent(button, text, false), ...args);
}

/**
 * Tuile en lecture : un lien vers la destination, grisé tant que le bouton n'en a pas.
 */
export function buttonLink(button: FormLayoutNode, hub: HubContext) {
  const text = {
    label: cssTileLabel(hub.labelOf(button)),
    description: button.description ? cssTileDesc(button.description) : null,
  };
  const link = hub.linkOf(button);
  if (!link) {
    return cssTile(
      buildTileContent(button, text, true),
      cssTile.cls("-reading"),
      cssTile.cls("-disabled"),
      dom.attr("title", DESTINATIONS[button.kind || "page"].missing),
    );
  }
  return cssTileLink(
    buildTileContent(button, text, true),
    cssTileLink.cls("-reading"),
    { href: link.href, target: link.target },
    link.target === "_blank" ? { rel: "noopener" } : null,
  );
}

function buildTileContent(button: FormLayoutNode, text: TileText, reading: boolean) {
  return [
    testId("tile"),
    cssTileIcon(DESTINATIONS[button.kind || "page"].icon, cssTileIcon.cls("-reading", reading), testId("icon")),
    cssTileText(text.label, text.description, cssTileText.cls("-reading", reading)),
  ];
}

const tileCss = `
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 124px;
  overflow: hidden;
  border: 1px solid ${theme.menuBorder};
  border-radius: 8px;
  background: ${theme.mainPanelBg};
  color: ${theme.text};
  text-decoration: none;
  transition: box-shadow 0.15s, border-color 0.15s, transform 0.15s;
  a&:hover, a&:active {
    text-decoration: none;
    color: ${theme.text};
  }
  /* Le survol n'existe qu'à la souris ; au doigt, il resterait affiché après l'appui. */
  @media (hover: hover) {
    a&:hover {
      border-color: ${vars.primaryBg};
      box-shadow: 0 6px 16px rgba(38, 38, 51, 0.12);
      transform: translateY(-2px);
    }
  }
  a&:active {
    border-color: ${vars.primaryBg};
    background: ${theme.hover};
  }
  a&:focus-visible {
    outline: 2px solid ${vars.primaryBg};
    outline-offset: 2px;
  }
  &-disabled {
    opacity: 0.55;
  }
  @media ${mediaXSmall} {
    &-reading {
      position: relative;
      flex-direction: row;
      min-height: 72px;
    }
  }
`;

const cssTile = styled("div", tileCss);

const cssTileLink = styled("a", tileCss);

const cssTileIcon = styled("div", `
  flex: none;
  display: grid;
  place-items: center;
  height: 64px;
  background: ${vars.primaryBg};
  font-size: 30px;
  line-height: 1;
  @media ${mediaXSmall} {
    &-reading {
      width: 72px;
      height: auto;
      font-size: 28px;
    }
  }
`);

const cssTileText = styled("div", `
  flex: 1;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 4px;
  padding: 14px 16px;
  @media ${mediaXSmall} {
    &-reading {
      min-width: 0;
      padding: 12px 38px 12px 14px;
    }
    /* Chevron, comme sur une entrée de liste : la ligne mène quelque part. */
    &-reading::after {
      content: "›";
      position: absolute;
      right: 14px;
      top: 50%;
      transform: translateY(-50%);
      font-size: 22px;
      color: ${theme.lightText};
    }
  }
`);

export const cssTileLabel = styled("div", `
  font-weight: 600;
  font-size: 15px;
  line-height: 1.3;
  overflow-wrap: break-word;
  hyphens: auto;
  @media ${mediaXSmall} {
    & {
      font-size: 16px;
    }
  }
`);

export const cssTileDesc = styled("div", `
  font-size: 13px;
  line-height: 1.35;
  color: ${theme.lightText};
  overflow-wrap: break-word;
  @media ${mediaXSmall} {
    & {
      font-size: 14px;
    }
  }
`);
