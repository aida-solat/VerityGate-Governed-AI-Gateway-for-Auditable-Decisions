"use client";

import { useState } from "react";
import { FilePen, Upload } from "lucide-react";
import { EvidenceDocument } from "@/lib/api";
import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/use-toast";
import { Card, Chip, Heading, PanelProps, inputClass, useLoad } from "./shared";

const CLEARANCE = ["public", "internal", "restricted"];

// "" = not chosen. A new document needs a choice, so that nobody publishes
// something confidential by overlooking the field.
const EMPTY = { id: "", title: "", source: "", domain: "", classification: "", groups: "", text: "" };

export function AdminPanel({ api, onError, domains }: PanelProps & { domains: string[] }) {
  const documents = useLoad(api.evidence, onError);
  const members = useLoad(api.members, onError);
  const [form, setForm] = useState(EMPTY);
  const [busy, setBusy] = useState(false);
  const [withdrawing, setWithdrawing] = useState<EvidenceDocument | null>(null);
  const { toast } = useToast();
  const set = (change: Partial<typeof EMPTY>) => setForm({ ...form, ...change });
  const id = form.id.trim();
  // An ID that exists makes this a revision, also if it was typed by hand.
  const current = documents.data?.find((d) => d.doc_id === id);
  const complete = !!(id && form.title.trim() && form.source.trim() && form.text.trim())
    && (!!current || !!(form.domain && form.classification));

  const publish = async () => {
    setBusy(true);
    try {
      const body = { title: form.title, source: form.source, text: form.text };
      const level = form.classification === "" ? undefined : Number(form.classification);
      const saved = await api.publish(id, current
        // What is left out keeps its value. The API refuses to widen access.
        ? { ...body, classification: level }
        : {
          ...body, domain: form.domain, classification: level,
          groups: form.groups.split(",").map((g) => g.trim()).filter(Boolean),
        });
      toast({
        title: `Published ${id}`, tone: "success",
        description: `Revision ${saved.revision} is active: ${audience(saved)}.`,
      });
      setForm(EMPTY);
      documents.reload();
    } catch (e) {
      onError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
      <Card>
        <Heading>Evidence</Heading>
        <div className="space-y-2">
          {documents.data?.map((d) => (
            <div key={d.doc_id} data-testid={`evidence-${d.doc_id}`}
              className={`rounded-lg border border-white/10 bg-ink/40 p-3 text-sm ${d.active ? "" : "opacity-50"}`}>
              <div className="flex flex-wrap items-center gap-2">
                <code className="text-accent">{d.doc_id}</code>
                <span className="text-slate-300">{d.title}</span>
                <span className="ml-auto flex gap-2">
                  <Button variant="outline" size="sm"
                    onClick={() => setForm({ ...EMPTY, id: d.doc_id, title: d.title, source: d.source })}>
                    <FilePen className="h-3.5 w-3.5" /> Revise
                  </Button>
                  {d.active && (
                    <Button variant="outline" size="sm" onClick={() => setWithdrawing(d)}>Withdraw</Button>
                  )}
                </span>
              </div>
              <div className="mt-2 flex flex-wrap gap-1">
                <Chip>{d.domain}</Chip><Chip>rev {d.revision}</Chip>
                <Chip>{d.chunks} {d.chunks === 1 ? "chunk" : "chunks"}</Chip>
                <Chip>{CLEARANCE[d.classification]}</Chip>
                {d.groups.map((g) => <Chip key={g}>group {g}</Chip>)}
                {!d.active && <Chip>withdrawn</Chip>}
              </div>
            </div>
          ))}
        </div>
      </Card>
      <div className="space-y-6">
        <Card>
          <Heading>{current ? `New revision of ${current.doc_id}` : "Publish a document"}</Heading>
          <div className="grid grid-cols-2 gap-3">
            {(["id", "title", "source"] as const).map((field) => (
              <div key={field} className="space-y-1">
                <Label htmlFor={field}>{field === "id" ? "Document ID" : field[0].toUpperCase() + field.slice(1)}</Label>
                <input id={field} value={form[field]} className={inputClass}
                  onChange={(e) => set({ [field]: e.target.value })} />
              </div>
            ))}
            <div className="space-y-1">
              <Label htmlFor="doc-domain">Domain</Label>
              <select id="doc-domain" value={current?.domain ?? form.domain} disabled={!!current}
                className={inputClass} onChange={(e) => set({ domain: e.target.value })}>
                <option value="" disabled>Choose…</option>
                {(current ? [current.domain] : domains).map((d) => <option key={d}>{d}</option>)}
              </select>
            </div>
            <div className="space-y-1">
              <Label htmlFor="doc-class">Classification</Label>
              <select id="doc-class" className={inputClass}
                value={form.classification || (current ? String(current.classification) : "")}
                onChange={(e) => set({ classification: e.target.value })}>
                <option value="" disabled>Choose…</option>
                {CLEARANCE.map((name, level) => (
                  <option key={name} value={level} disabled={!!current && level < current.classification}>
                    {name}
                  </option>
                ))}
              </select>
            </div>
            <div className="space-y-1">
              <Label htmlFor="doc-groups">Groups (empty = everyone)</Label>
              <input id="doc-groups" className={inputClass} disabled={!!current} placeholder="group-a, group-b"
                value={current ? current.groups.join(", ") : form.groups}
                onChange={(e) => set({ groups: e.target.value })} />
            </div>
          </div>
          {current && (
            <p className="mt-3 text-xs text-slate-400">
              Now: {audience(current)}. A revision keeps this. The classification can only be raised.
            </p>
          )}
          <div className="mt-3 space-y-1">
            <Label htmlFor="doc-text">Text or Markdown</Label>
            <textarea id="doc-text" rows={4} value={form.text} className={inputClass}
              onChange={(e) => set({ text: e.target.value })} />
          </div>
          <div className="mt-3 flex gap-2">
            <Button disabled={busy || !complete} onClick={publish}>
              <Upload className="h-4 w-4" />
              {busy ? "Publishing..." : current ? "Publish revision" : "Publish"}
            </Button>
            {form !== EMPTY && <Button variant="outline" onClick={() => setForm(EMPTY)}>Clear</Button>}
          </div>
        </Card>
        <Card>
          <Heading>Members</Heading>
          {members.data?.map((m) => (
            <div key={m.subject} className="flex flex-wrap items-center gap-2 border-b border-white/5 py-2 text-sm">
              <span className="w-24 text-slate-200">{m.subject}</span>
              {m.roles.map((r) => <Chip key={r}>{r}</Chip>)}
              <Chip>{CLEARANCE[m.clearance]}</Chip>
              {m.groups.map((g) => <Chip key={g}>group {g}</Chip>)}
              {!m.active && <Chip>inactive</Chip>}
            </div>
          ))}
        </Card>
      </div>
      {withdrawing && (
        <WithdrawDialog api={api} onError={onError} document={withdrawing}
          onClose={() => { setWithdrawing(null); documents.reload(); }} />
      )}
    </div>
  );
}

function audience(d: EvidenceDocument): string {
  return `${CLEARANCE[d.classification]}, ${d.groups.length ? `only group ${d.groups.join(" or ")}` : "all groups"}`;
}

// Prevents a slip. What an administrator may withdraw is decided by the API.
function WithdrawDialog({ api, onError, document, onClose }:
  PanelProps & { document: EvidenceDocument; onClose: () => void }) {
  const [busy, setBusy] = useState(false);
  const withdraw = async () => {
    setBusy(true);
    try {
      await api.revoke(document.doc_id);
    } catch (e) {
      onError(e);
    }
    onClose();
  };
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Withdraw {document.doc_id}?</DialogTitle>
          <DialogDescription>
            “{document.title}”, revision {document.revision}. This takes effect at once and is
            recorded under your name.
          </DialogDescription>
        </DialogHeader>
        <ul className="list-disc space-y-2 pl-5 text-sm text-slate-300">
          <li><b>Searches</b> no longer find it. New questions may get no answer.</li>
          <li><b>Citations</b> in earlier answers stay in the ledger and can still be checked.</li>
          <li><b>Pending reviews</b> that cite it can no longer be approved or corrected, only rejected.</li>
          <li><b>Cached answers</b> of your whole company are no longer used, and retries of requests
            that cite it are refused.</li>
        </ul>
        <p className="mt-3 text-xs text-slate-400">
          To bring it back, publish a new revision. Its classification and groups are kept.
        </p>
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="outline" size="sm" autoFocus disabled={busy} onClick={onClose}>Keep it</Button>
          <Button variant="reject" size="sm" disabled={busy} onClick={withdraw}>Withdraw</Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}
