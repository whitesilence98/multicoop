import { useEffect, useRef, useState } from "react";
import { FolderOpen, Plus, Trash2 } from "lucide-react";
import { api, Project } from "../lib/api";

/** Header switcher: pick, name, and swap the active project folder that
 * agents' read_file/write_file/list_dir/terminal calls run against. */
export default function ProjectsBar() {
  const [projects, setProjects] = useState<Project[]>([]);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState("");
  const ref = useRef<HTMLDivElement>(null);

  const refresh = () => api.listProjects().then(setProjects).catch(() => {});

  useEffect(() => {
    refresh();
  }, []);

  useEffect(() => {
    const onClickAway = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onClickAway);
    return () => document.removeEventListener("mousedown", onClickAway);
  }, []);

  const active = projects.find((p) => p.is_active);

  const addProject = async () => {
    setError("");
    const picked = await window.aiemployer?.pickDirectory();
    if (!picked) return;
    const name = window.prompt("Name this project:", picked.split(/[\\/]/).pop() || picked);
    if (!name) return;
    try {
      await api.createProject(name, picked);
      await refresh();
    } catch (e) {
      setError(String(e));
    }
  };

  const activate = async (id: number) => {
    await api.activateProject(id);
    await refresh();
  };

  const remove = async (id: number) => {
    setError("");
    try {
      await api.deleteProject(id);
      await refresh();
    } catch (e) {
      setError(String(e));
    }
  };

  return (
    <div className="relative" ref={ref}>
      <button
        className="flex items-center gap-1.5 text-xs font-bold uppercase tracking-wider text-text-muted hover:text-neon transition-colors"
        onClick={() => setOpen((v) => !v)}
        title={active?.path || ""}
      >
        <FolderOpen size={14} />
        {active?.name || "no project"}
      </button>

      {open && (
        <div className="absolute left-0 top-full mt-2 w-64 panel border-glow/40 p-2 z-50">
          {error && (
            <div className="mb-2 rounded border border-danger/50 bg-danger/10 px-2 py-1 text-[10px] text-danger">
              {error}
            </div>
          )}
          <div className="space-y-1 max-h-56 overflow-y-auto">
            {projects.map((p) => (
              <div
                key={p.id}
                className={`flex items-center gap-2 rounded px-2 py-1.5 text-xs cursor-pointer ${
                  p.is_active ? "bg-glow-dim text-white" : "text-text-muted hover:text-text-primary"
                }`}
                onClick={() => activate(p.id)}
                title={p.path}
              >
                <span className="truncate flex-1">{p.name}</span>
                {!p.is_active && (
                  <button
                    className="hover:text-danger transition-colors"
                    onClick={(e) => {
                      e.stopPropagation();
                      remove(p.id);
                    }}
                    title="Delete project"
                  >
                    <Trash2 size={12} />
                  </button>
                )}
              </div>
            ))}
          </div>
          <button
            className="btn-ghost w-full mt-2 flex items-center justify-center gap-1.5 text-[10px]"
            onClick={addProject}
          >
            <Plus size={12} />
            Add project…
          </button>
        </div>
      )}
    </div>
  );
}
