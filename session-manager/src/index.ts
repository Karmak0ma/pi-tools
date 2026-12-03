/**
 * session-manager: a /sessions browser and short generated session titles.
 *
 * Why /sessions and not /resume: Pi handles `/resume` and `pi -r` itself,
 * before extension commands run, and offers no hook to replace that picker.
 * The user chose a separate command over patching Pi internals.
 *
 * Title rule (agreed with the user):
 * - A generated title is always saved in this extension's index.
 * - It is also set as the Pi session name, but only when the session has no
 *   name yet. Subagent sessions start with `--name explore` and similar; that
 *   name is the Herdr pane title and must not change.
 * - Only new sessions get titles (first prompt). Old sessions are not
 *   back-filled, to avoid a large token cost.
 */
import { utimesSync, statSync } from "node:fs";
import { getAgentDir, SessionManager, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Catalog } from "./catalog.ts";
import { deleteSessionFile } from "./delete.ts";
import { getPaths, loadConfig } from "./config.ts";
import type { SessionMeta } from "./scan.ts";
import { SessionStore } from "./store.ts";
import { generateTitle } from "./title.ts";
import { createSessionsComponent, type PickerResult } from "./ui.ts";

export default function sessionManager(pi: ExtensionAPI): void {
  const paths = getPaths(getAgentDir());
  const store = new SessionStore(paths.indexFile);
  const inflight = new Set<string>();
  let reportedTitleError = false;

  pi.on("before_agent_start", (event, ctx) => {
    if (event.messageType !== "user" || !event.prompt.trim()) return;
    const config = loadConfig(paths.configFile);
    if (!config.generateTitles) return;
    const sm = ctx.sessionManager;
    const id = sm.getSessionId();
    if (!sm.getSessionFile() || inflight.has(id)) return; // No file: --no-session.
    store.reload();
    if (store.get(id)?.title) return;
    // "New sessions only": a resumed old session already has user messages.
    // The current prompt may or may not be in the entries yet, so allow one.
    const userMessages = sm.getEntries().filter((e) => e.type === "message" && e.message.role === "user").length;
    if (userMessages > 1) return;

    inflight.add(id);
    // Do not await: the title must never delay the user's turn.
    void generateTitle(ctx, config.titleModel, event.prompt)
      .then((title) => {
        if (!title) return;
        store.update(id, { title });
        try {
          // ctx is stale (throws) if the user switched session meanwhile.
          if (ctx.sessionManager.getSessionId() === id && !pi.getSessionName()) pi.setSessionName(title);
        } catch {
          // The index still has the title; /sessions shows it.
        }
      })
      .catch((error) => {
        if (reportedTitleError) return;
        reportedTitleError = true; // Once per process, not on every session.
        try {
          if (ctx.hasUI) ctx.ui.notify(`session-manager: title not generated (${error instanceof Error ? error.message : String(error)})`, "warning");
        } catch {
          // Stale ctx: nothing to report to.
        }
      })
      .finally(() => inflight.delete(id));
  });

  pi.registerCommand("sessions", {
    description: "Browse, search, archive, rename and delete sessions in all folders",
    handler: async (_args, ctx) => {
      if (ctx.mode !== "tui") {
        ctx.ui.notify("/sessions needs the interactive TUI", "error");
        return;
      }
      store.reload();
      const currentSessionFile = ctx.sessionManager.getSessionFile();
      let requestRender = () => {};
      const catalog = new Catalog({ sessionsDir: paths.sessionsDir, cacheFile: paths.cacheFile }, () => requestRender());

      const renameSession = async (meta: SessionMeta, name: string) => {
        if (meta.path === currentSessionFile) {
          pi.setSessionName(name);
          return;
        }
        // Same as Pi's own picker rename: append a session_info entry.
        // Then put the old mtime back: a rename is not "activity", and the
        // list sorts by activity.
        const before = statSync(meta.path);
        SessionManager.open(meta.path).appendSessionInfo(name);
        utimesSync(meta.path, before.atime, before.mtime);
      };

      let result: PickerResult;
      try {
        result = await ctx.ui.custom<PickerResult>(
          (tui, theme, keybindings, done) => {
            requestRender = () => tui.requestRender();
            return createSessionsComponent(tui, theme, keybindings, done, {
              catalog,
              store,
              currentCwd: ctx.cwd,
              currentSessionFile,
              renameSession,
              deleteSession: (meta) => deleteSessionFile(meta.path),
            });
          },
          { overlay: true, overlayOptions: { width: "100%", maxHeight: "100%" } },
        );
      } finally {
        requestRender = () => {};
        catalog.close();
      }

      if (result?.action === "open" && result.path !== currentSessionFile) {
        await ctx.switchSession(result.path);
      } else if (result?.action === "new") {
        await ctx.newSession();
      }
    },
  });
}
