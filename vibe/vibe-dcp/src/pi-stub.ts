/**
 * The names pi-dcp imports from Pi's packages, without Pi.
 *
 * pi-dcp needs almost nothing from Pi at run time: one constant, one schema
 * helper, and widgets for Pi's terminal UI, which Vibe never draws. Loading the
 * real packages takes seconds, and Vibe waits at most 15 for a context tool.
 *
 * If pi-dcp imports a new name, Node refuses to start the server and names it,
 * so a missing stand-in cannot go unnoticed.
 */

/** The project folder pi-dcp looks in for its settings. */
export const CONFIG_DIR_NAME = ".vibe";

export function StringEnum(values: readonly string[], options: object = {}): object {
  return { type: "string", enum: [...values], ...options };
}

class NoWidget {
  constructor() {
    throw new Error("Pi's widgets do not exist under Vibe");
  }
}
export { NoWidget as Box, NoWidget as Markdown, NoWidget as Spacer, NoWidget as Text, NoWidget as ExtensionSelectorComponent };

function noTerminal(): never {
  throw new Error("Pi's terminal does not exist under Vibe");
}
export { noTerminal as keyHint, noTerminal as rawKeyHint, noTerminal as matchesKey, noTerminal as truncateToWidth, noTerminal as visibleWidth, noTerminal as getMarkdownTheme };
export const Key = {};
