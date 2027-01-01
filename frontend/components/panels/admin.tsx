"use client";

import { useState } from "react";
import { Upload } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/use-toast";
import { Card, Chip, Heading, PanelProps, inputClass, useLoad } from "./shared";

const CLEARANCE = ["public", "internal", "restricted"];

export function AdminPanel({ api, onError, domains }: PanelProps & { domains: string[] }) {
  const documents = useLoad(api.evidence, onError);
  const members = useLoad(api.members, onError);
  const [form, setForm] = useState({ id: "", title: "", source: "", domain: domains[0], text: "" });
  const [busy, setBusy] = useState(false);
  const { toast } = useToast();
  const complete = Object.values(form).every((v) => v.trim());

  const publish = async () => {
    setBusy(true);
    try {
      const { id, ...body } = form;
      const saved = await api.publish(id, body);
      toast({ title: `Published ${id}`, description: `Revision ${saved.revision} is active.`, tone: "success" });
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
            <div key={d.doc_id} className={`rounded-lg border border-white/10 bg-ink/40 p-3 text-sm ${d.active ? "" : "opacity-50"}`}>
              <div className="flex flex-wrap items-center gap-2">
                <code className="text-accent">{d.doc_id}</code>
                <span className="text-slate-300">{d.title}</span>
                {d.active && (
                  <Button variant="outline" size="sm" className="ml-auto"
                    onClick={() => api.revoke(d.doc_id).then(documents.reload).catch(onError)}>
                    Withdraw
                  </Button>
                )}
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
          <Heading>Publish a document or a new revision</Heading>
          <div className="grid grid-cols-2 gap-3">
            {(["id", "title", "source"] as const).map((field) => (
              <div key={field} className="space-y-1">
                <Label htmlFor={field}>{field === "id" ? "Document ID" : field[0].toUpperCase() + field.slice(1)}</Label>
                <input id={field} value={form[field]} className={inputClass}
                  onChange={(e) => setForm({ ...form, [field]: e.target.value })} />
              </div>
            ))}
            <div className="space-y-1">
              <Label htmlFor="doc-domain">Domain</Label>
              <select id="doc-domain" value={form.domain} className={inputClass}
                onChange={(e) => setForm({ ...form, domain: e.target.value })}>
                {domains.map((d) => <option key={d}>{d}</option>)}
              </select>
            </div>
          </div>
          <div className="mt-3 space-y-1">
            <Label htmlFor="doc-text">Text or Markdown</Label>
            <textarea id="doc-text" rows={4} value={form.text} className={inputClass}
              onChange={(e) => setForm({ ...form, text: e.target.value })} />
          </div>
          <Button className="mt-3" disabled={busy || !complete} onClick={publish}>
            <Upload className="h-4 w-4" /> {busy ? "Publishing..." : "Publish"}
          </Button>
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
    </div>
  );
}
