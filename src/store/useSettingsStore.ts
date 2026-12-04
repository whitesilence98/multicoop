import { create } from "zustand";

export interface ProxySettings {
  enabled: boolean;
  protocol: "http" | "https" | "socks5";
  host: string;
  port: number | null;
  username: string;
  password: string; // empty string = keep stored password
}

/** Global runtime knobs only — per-API key/base_url/model now live in the
 * Connections tab (useProvidersStore / Provider table). */
export interface RuntimeSettings {
  timeout_seconds: number;
  max_retries: number;
  proxy: ProxySettings;
  user_color: string; // chat highlight color for the human user
}

export interface SettingsOut {
  timeout_seconds: number;
  max_retries: number;
  proxy: {
    enabled: boolean;
    protocol: string;
    host: string;
    port: number | null;
    username: string;
    password?: string;
  };
  user_color: string;
}

interface SettingsState {
  // Form state
  form: RuntimeSettings;
  // Server state
  loading: boolean;
  saving: boolean;
  error: string | null;
  savedAt: string | null;

  load: () => Promise<void>;
  save: () => Promise<boolean>;
  update: (patch: Partial<RuntimeSettings>) => void;
  updateProxy: (patch: Partial<ProxySettings>) => void;
}

const DEFAULT_FORM: RuntimeSettings = {
  timeout_seconds: 120,
  max_retries: 3,
  proxy: {
    enabled: false,
    protocol: "http",
    host: "",
    port: null,
    username: "",
    password: "",
  },
  user_color: "#00FF9D",
};

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`/api${path}`, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!res.ok) {
    const detail = await res.text();
    throw new Error(`${res.status}: ${detail}`);
  }
  return res.json() as Promise<T>;
}

export const useSettingsStore = create<SettingsState>((set, get) => ({
  form: { ...DEFAULT_FORM, proxy: { ...DEFAULT_FORM.proxy } },
  loading: false,
  saving: false,
  error: null,
  savedAt: null,

  load: async () => {
    set({ loading: true, error: null });
    try {
      const s = await req<SettingsOut>("/settings");
      set({
        form: {
          timeout_seconds: s.timeout_seconds,
          max_retries: s.max_retries,
          proxy: {
            enabled: s.proxy?.enabled ?? false,
            protocol: (s.proxy?.protocol as ProxySettings["protocol"]) || "http",
            host: s.proxy?.host ?? "",
            port: s.proxy?.port ?? null,
            username: s.proxy?.username ?? "",
            password: "", // never echo stored proxy password
          },
          user_color: s.user_color || "#00FF9D",
        },
        loading: false,
      });
    } catch (e) {
      set({ error: String(e), loading: false });
    }
  },

  save: async () => {
    set({ saving: true, error: null });
    try {
      await req<SettingsOut>("/settings", {
        method: "PUT",
        body: JSON.stringify(get().form),
      });
      set({ saving: false, savedAt: new Date().toISOString() });
      return true;
    } catch (e) {
      set({ saving: false, error: String(e) });
      return false;
    }
  },

  update: (patch) => set((s) => ({ form: { ...s.form, ...patch } })),
  updateProxy: (patch) =>
    set((s) => ({ form: { ...s.form, proxy: { ...s.form.proxy, ...patch } } })),
}));
