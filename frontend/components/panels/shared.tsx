"use client";

import { ReactNode, useCallback, useEffect, useState } from "react";
import { Citation, ReviewNote } from "@/lib/api";
import { Button } from "@/components/ui/button";

const STATUS_STYLES: Record<string, string> = {
  allowed: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  warned: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  needs_review: "bg-sky-500/15 text-sky-300 border-sky-500/30",
  rejected: "bg-rose-500/15 text-rose-300 border-rose-500/30",
};

export function StatusBadge({ status }: { status: string }) {
  return (
    <span className={`rounded-full border px-2.5 py-0.5 text-xs font-medium ${STATUS_STYLES[status] || ""}`}>
      {status}
    </span>
  );
}

export function Card({ children, className = "" }: { children: ReactNode; className?: string }) {
  return (
    <div className={`rounded-2xl border border-white/10 bg-panel/60 backdrop-blur p-5 shadow-xl ${className}`}>
      {children}
    </div>
  );
}

export function Heading({ children }: { children: ReactNode }) {
  return (
    <h2 className="mb-4 text-sm font-semibold uppercase tracking-wide text-slate-400">{children}</h2>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="py-8 text-center text-sm text-slate-400">{children}</p>;
}

export function Chip({ children }: { children: ReactNode }) {
  return (
    <span className="rounded-full border border-white/10 bg-white/5 px-2 py-0.5 text-[11px] text-slate-400">
      {children}
    </span>
  );
}

export function FailedChecks({ checks, mandatory }: { checks: string[]; mandatory?: boolean }) {
  if (!checks.length && !mandatory) return null;
  return (
    <div className="flex flex-wrap gap-1">
      {mandatory && (
        <span className="rounded bg-sky-500/15 px-2 py-0.5 text-[11px] font-medium text-sky-300">
          policy requires a person
        </span>
      )}
      {checks.map((c) => (
        <span key={c} className="rounded bg-rose-500/15 px-2 py-0.5 text-[11px] font-medium text-rose-300">
          {c}
        </span>
      ))}
    </div>
  );
}

// How a chunk was found, in the order the channels ran.
function foundBy(c: Citation): string {
  const r = c.retrieval;
  const parts = [];
  if (r.lexical_rank) parts.push(`keyword #${r.lexical_rank}`);
  if (r.dense_rank) parts.push(`meaning #${r.dense_rank}`);
  if (r.relevance != null) parts.push(`reranked ${r.relevance.toFixed(2)}`);
  return parts.join(" · ");
}

export function Citations({ items }: { items: Citation[] }) {
  return (
    <div className="space-y-1">
      {items.map((c) => (
        <div key={`${c.doc_id}-${c.chunk}`} className="rounded bg-white/5 px-2 py-1 text-xs text-slate-400">
          <span className="text-accent">[{c.doc_id}]</span>{" "}
          <span className="text-slate-500">
            rev {c.revision}
            {c.source && ` · ${c.source}`}
            {foundBy(c) && ` · ${foundBy(c)}`}
          </span>
          <p className="mt-0.5">{c.snippet}</p>
        </div>
      ))}
    </div>
  );
}

/** Fetched only on request, because every reading is recorded. */
export function Note({ api, onError, id }: PanelProps & { id: string }) {
  const [note, setNote] = useState<ReviewNote | null>(null);
  if (!note) {
    return (
      <Button variant="outline" size="sm" onClick={() => api.note(id).then(setNote).catch(onError)}>
        Show reviewer&apos;s note
      </Button>
    );
  }
  return (
    <p className="whitespace-pre-wrap text-xs text-slate-300">
      <span className="text-slate-500">Note: </span>
      {note.note ?? (note.erased ? "erased" : "none was written")}
    </p>
  );
}

export function Detail({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="rounded-lg bg-ink/60 p-2">
      <p className="text-[10px] uppercase tracking-wide text-slate-500">{label}</p>
      <p className="break-words text-slate-300">{value}</p>
    </div>
  );
}

export function Kpi({ icon, label, value }: { icon: ReactNode; label: string; value: string }) {
  return (
    <Card>
      <div className="flex items-center gap-3">
        <div className="rounded-lg bg-accent/15 p-2 text-accent">{icon}</div>
        <div>
          <p className="text-xs text-slate-400">{label}</p>
          <p className="text-xl font-semibold text-white">{value}</p>
        </div>
      </div>
    </Card>
  );
}

export const inputClass =
  "w-full rounded-lg border border-white/10 bg-ink/60 px-3 py-2 text-sm text-slate-200 outline-none focus:border-accent";

/** Loads once and whenever `reload` is called. Errors go to `onError`. */
export function useLoad<T>(load: () => Promise<T>, onError: (e: unknown) => void) {
  const [data, setData] = useState<T | null>(null);
  const reload = useCallback(
    () => load().then(setData).catch(onError),
    // The panel is remounted when the person or tenant changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [],
  );
  useEffect(() => {
    reload();
  }, [reload]);
  return { data, reload };
}

export interface PanelProps {
  api: import("@/lib/api").Api;
  onError: (e: unknown) => void;
}
