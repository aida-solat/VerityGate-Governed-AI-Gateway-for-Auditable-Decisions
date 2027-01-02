"use client";

import { Activity, Anchor, CheckCircle2, GitBranch } from "lucide-react";
import { Anchoring } from "@/lib/api";
import {
  Accordion, AccordionContent, AccordionItem, AccordionTrigger,
} from "@/components/ui/accordion";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Card, Detail, Empty, Kpi, Note, PanelProps, StatusBadge, useLoad } from "./shared";

function anchorText(a: Anchoring | null): string {
  if (!a) return "…";
  if (a.status === "anchored") {
    return a.unanchored_tail ? `up to #${a.anchored_through}, ${a.unanchored_tail} since` : "up to date";
  }
  return { not_configured: "not set up", missing: "none yet", invalid: "MISMATCH" }[a.status];
}

export function LedgerPanel({ api, onError }: PanelProps) {
  const entries = useLoad(api.ledger, onError);
  const events = useLoad(api.events, onError);
  const verification = useLoad(api.verify, onError);
  const anchoring = useLoad(api.anchoring, onError);
  const v = verification.data;
  const cost = entries.data?.reduce((sum, e) => sum + e.cost_usd, 0) ?? 0;

  return (
    <>
      <div className="mb-6 grid grid-cols-2 gap-4 lg:grid-cols-4">
        <Kpi icon={<GitBranch className="h-5 w-5" />} label="Hash chain"
          value={!v ? "…" : v.valid ? "consistent" : `broken: ${v.reason}`} />
        <Kpi icon={<Anchor className="h-5 w-5" />} label="Signed checkpoint"
          value={anchorText(anchoring.data)} />
        <Kpi icon={<Activity className="h-5 w-5" />} label="Decisions · events"
          value={v ? `${v.entries} · ${v.events}` : "…"} />
        <Kpi icon={<CheckCircle2 className="h-5 w-5" />} label="Model cost (latest 100)"
          value={`$${cost.toFixed(4)}`} />
      </div>
      <Card>
        <Tabs defaultValue="decisions">
          <TabsList>
            <TabsTrigger value="decisions">Decisions</TabsTrigger>
            <TabsTrigger value="events">Events</TabsTrigger>
          </TabsList>
          <TabsContent value="decisions">
            <p className="mb-2 text-xs text-slate-500">
              Auditors see who, what and why. Prompts and answers are not shown here.
            </p>
            {entries.data?.length === 0 && <Empty>No decisions yet.</Empty>}
            <Accordion type="single" collapsible className="w-full">
              {entries.data?.map((e) => (
                <AccordionItem key={e.decision_id} value={e.decision_id}>
                  <AccordionTrigger className="px-1">
                    <div className="flex flex-1 flex-wrap items-center gap-3 text-sm">
                      <span className="text-slate-500">#{e.seq}</span>
                      <StatusBadge status={e.status} />
                      <span className="text-slate-400">{e.requester_subject}</span>
                      <span className="text-slate-500">{e.domain} · {e.risk_level} risk</span>
                      <code className="ml-auto mr-2 text-[11px] text-slate-400">
                        {e.event_hash.slice(0, 16)}…
                      </code>
                    </div>
                  </AccordionTrigger>
                  <AccordionContent className="px-1">
                    <div className="grid grid-cols-2 gap-2 text-xs md:grid-cols-4">
                      <Detail label="Decision ID" value={e.decision_id.slice(0, 12)} />
                      <Detail label="Original gate" value={e.gate_status} />
                      <Detail label="Review" value={e.review_action
                        ? `${e.review_action} by ${e.reviewer_subject}` : "none"} />
                      <Detail label="Requested risk" value={e.requested_risk} />
                      <Detail label="Faithfulness" value={e.faithfulness} />
                      <Detail label="Coverage" value={e.citation_coverage} />
                      <Detail label="Policies applied" value={[
                        e.domain, ...(e.provenance.evaluation.combined_with ?? []),
                      ].join(", ")} />
                      <Detail label="Policy version" value={e.provenance.evaluation.policy_version} />
                      <Detail label="Judge" value={e.provenance.evaluation.judge} />
                      <Detail label="Evidence" value={e.provenance.citations.length
                        ? e.provenance.citations.map((c) => `${c.doc_id} r${c.revision}`).join(", ")
                        : "none"} />
                      <Detail label="Retrieval" value={e.provenance.retrieval?.method ?? "cached"} />
                      <Detail label="Reused from"
                        value={e.provenance.cache?.source_decision_id.slice(0, 12) ?? "-"} />
                      <Detail label="Latency" value={`${Math.round(e.latency_ms)} ms`} />
                    </div>
                    {e.review_action && (
                      <div className="mt-2"><Note api={api} onError={onError} id={e.decision_id} /></div>
                    )}
                  </AccordionContent>
                </AccordionItem>
              ))}
            </Accordion>
          </TabsContent>
          <TabsContent value="events">
            <div className="space-y-1">
              {events.data?.map((e) => {
                const actor = JSON.parse(e.envelope).actor;
                return (
                  <div key={e.seq} className="flex flex-wrap gap-3 rounded bg-ink/40 px-3 py-1.5 text-xs">
                    <span className="w-10 text-slate-500">#{e.seq}</span>
                    <span className="w-40 text-slate-200">{e.event_type}</span>
                    <span className="text-slate-400">{actor.subject ?? "operator tooling"}</span>
                    <code className="ml-auto text-slate-500">{e.event_hash.slice(0, 16)}…</code>
                  </div>
                );
              })}
            </div>
          </TabsContent>
        </Tabs>
      </Card>
    </>
  );
}
