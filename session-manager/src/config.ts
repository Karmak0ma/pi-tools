/**
 * Extension configuration and file locations.
 *
 * Config file: <agentDir>/session-manager.json, for example
 *   { "titleModel": "openai-codex/gpt-6-luna" }
 * Same place and style as other pi-tools extensions (pi-dcp uses
 * <agentDir>/dcp_settings.json). All keys are optional.
 */
import { readFileSync } from "node:fs";
import path from "node:path";

export interface SessionManagerConfig {
  /**
   * Model for generated titles, as `provider/model-id`. A small, fast model
   * is enough: the task is one short line.
   */
  titleModel: string;
  /** Set false to stop generating titles for new sessions. */
  generateTitles: boolean;
}

export const DEFAULT_CONFIG: SessionManagerConfig = {
  titleModel: "openai-codex/gpt-6-luna",
  generateTitles: true,
};

export interface Paths {
  sessionsDir: string;
  configFile: string;
  /** User state: titles and archive flags. Do not delete. */
  indexFile: string;
  /** Derived scan cache. Safe to delete; it is rebuilt. */
  cacheFile: string;
}

export function getPaths(agentDir: string): Paths {
  const dataDir = path.join(agentDir, "session-manager");
  return {
    sessionsDir: path.join(agentDir, "sessions"),
    configFile: path.join(agentDir, "session-manager.json"),
    indexFile: path.join(dataDir, "index.json"),
    cacheFile: path.join(dataDir, "scan-cache.json"),
  };
}

export function loadConfig(file: string): SessionManagerConfig {
  try {
    const raw = JSON.parse(readFileSync(file, "utf8"));
    return {
      titleModel: typeof raw.titleModel === "string" && raw.titleModel.includes("/") ? raw.titleModel : DEFAULT_CONFIG.titleModel,
      generateTitles: typeof raw.generateTitles === "boolean" ? raw.generateTitles : DEFAULT_CONFIG.generateTitles,
    };
  } catch {
    return { ...DEFAULT_CONFIG };
  }
}
