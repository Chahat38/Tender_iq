/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** API base for the built app; defaults to same-origin "/api". */
  readonly VITE_API_BASE?: string;
  /** Shared token for the optional on-demand analysis endpoints. */
  readonly VITE_ANALYSIS_TOKEN?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
