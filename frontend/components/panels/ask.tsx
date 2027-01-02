"use client";

import { useState } from "react";
import { RefreshCw, Send } from "lucide-react";
import { CompletionResponse, Outcome } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from "@/components/ui/select";
import { useToast } from "@/components/ui/use-toast";
import {
  Card, Chip, Citations, Empty, FailedChecks, Heading, PanelProps, StatusBadge, inputClass, useLoad,
} from "./shared";

export function AskPanel({ api, onError, domains }: PanelProps & { domains: string[] }) {
  const [prompt, setPrompt] = useState("Which applicants must be escalated to a senior underwriter?");
  const [risk, setRisk] = useState("low");
  const [domain, setDomain] = useState(domains.includes("underwriting") ? "underwriting" : domains[0]);
  const [useRag, setUseRag] = useState(true);
  const [loading, setLoading] = useState(false);
  const [resp, setResp] = useState<CompletionResponse | null>(null);
  const mine = useLoad(api.myDecisions, onError);
  const { toast } = useToast();

  const submit = async () => {
    setLoading(true);
    try {
      const r = await api.complete({ prompt, risk_level: risk, domain, use_rag: useRag });
      setResp(r);
      toast({
        title: `Decision: ${r.status}`,
        description: `${r.provider} · faithfulness ${r.evaluation.faithfulness}`,
        tone: r.status === "allowed" ? "success" : r.status === "rejected" ? "error" : "warning",
      });
    } catch (e) {
      setResp(null);
      onError(e);
    } finally {
      setLoading(false);
      mine.reload();
    }
  };

  return (
    <div className="grid grid-cols-1 gap-6 lg:grid-cols-2">
      <Card>
        <Heading>Ask</Heading>
        <textarea
          aria-label="Prompt" value={prompt} rows={4}
          onChange={(e) => setPrompt(e.target.value)} className={`${inputClass} resize-none p-3`}
        />
        <div className="mt-3 grid grid-cols-2 gap-3">
          <div className="space-y-1">
            <Label htmlFor="risk">Risk level</Label>
            <Select value={risk} onValueChange={setRisk}>
              <SelectTrigger id="risk"><SelectValue /></SelectTrigger>
              <SelectContent>
                {["low", "medium", "high"].map((r) => <SelectItem key={r} value={r}>{r}</SelectItem>)}
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1">
            <Label htmlFor="domain">Domain</Label>
            <Select value={domain} onValueChange={setDomain}>
              <SelectTrigger id="domain"><SelectValue /></SelectTrigger>
              <SelectContent>
                {domains.map((d) => <SelectItem key={d} value={d}>{d}</SelectItem>)}
              </SelectContent>
            </Select>
          </div>
        </div>
        <p className="mt-2 text-xs text-slate-500">
          Both are only your claim. The server adds the rules of every other domain that the question
          concerns, and can raise the risk.
        </p>
        <div className="mt-3 flex items-center gap-2">
          <Checkbox id="rag" checked={useRag} onCheckedChange={(v) => setUseRag(v === true)} />
          <Label htmlFor="rag" className="cursor-pointer">Search the evidence</Label>
        </div>
        <Button onClick={submit} disabled={loading || !prompt.trim()} className="mt-4 w-full">
          <Send className="h-4 w-4" />
          {loading ? "Governing..." : "Run governed completion"}
        </Button>

        {resp && (
          <div className="mt-5 space-y-3">
            <Separator />
            <div className="flex items-center justify-between">
              <StatusBadge status={resp.status} />
              <span className="text-xs text-slate-500">
                {resp.provider} · {Math.round(resp.timings.total)} ms{resp.cached && " · cached"}
              </span>
            </div>
            <p className="text-xs text-slate-400">
              Decision <code>{resp.decision_id.slice(0, 12)}</code>
              {resp.cache && (
                <> · reused from <code>{resp.cache.source_decision_id.slice(0, 12)}</code></>
              )}
              {resp.receipt && (
                <> · receipt #{resp.receipt.seq} <code>{resp.receipt.event_hash.slice(0, 12)}</code></>
              )}
            </p>
            <p className="rounded-lg bg-ink/60 p-3 text-sm text-slate-300">{resp.output}</p>
            <div className="flex flex-wrap gap-2">
              <Chip>faithfulness {resp.evaluation.faithfulness}</Chip>
              <Chip>coverage {resp.evaluation.citation_coverage}</Chip>
              <Chip>
                policy {[resp.evaluation.policy, ...resp.evaluation.combined_with].join(" + ")}
                {" @ "}{resp.evaluation.policy_version.slice(0, 8)}
              </Chip>
              <Chip>judge {resp.evaluation.judge}
                {resp.evaluation.judge_fallback_reason && ` (${resp.evaluation.judge_fallback_reason})`}
              </Chip>
              {resp.risk_level !== resp.requested_risk && (
                <Chip>risk raised to {resp.risk_level}</Chip>
              )}
            </div>
            <FailedChecks checks={resp.evaluation.failed_checks}
              mandatory={resp.evaluation.human_review_required} />
            <Citations items={resp.citations} />
          </div>
        )}
      </Card>

      <Card>
        <div className="flex items-start justify-between">
          <Heading>My requests</Heading>
          <Button variant="outline" size="icon" aria-label="Refresh my requests" onClick={mine.reload}>
            <RefreshCw className="h-4 w-4" />
          </Button>
        </div>
        {mine.data?.length === 0 && <Empty>Your requests appear here.</Empty>}
        <div className="space-y-2">
          {mine.data?.map((d) => (
            <MyDecision key={`${d.decision_id}-${d.status}`} api={api} onError={onError}
              id={d.decision_id} status={d.status} gate={d.gate_status} domain={d.domain} />
          ))}
        </div>
      </Card>
    </div>
  );
}

function MyDecision({ api, onError, id, status, gate, domain }:
  PanelProps & { id: string; status: string; gate: string; domain: string }) {
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  return (
    <div className="rounded-lg border border-white/10 bg-ink/40 p-3">
      <div className="flex items-center gap-3">
        <StatusBadge status={status} />
        <span className="text-xs text-slate-500">{domain}</span>
        <code className="text-[11px] text-slate-400">{id.slice(0, 12)}</code>
        <Button variant="outline" size="sm" className="ml-auto"
          onClick={() => api.outcome(id).then(setOutcome).catch(onError)}>
          Show outcome
        </Button>
      </div>
      {status !== gate && <p className="mt-2 text-xs text-slate-500">The gate first said {gate}.</p>}
      {outcome && (
        <p className="mt-2 text-sm text-slate-300">
          {outcome.corrected && <span className="text-amber-300">Corrected by a reviewer: </span>}
          {outcome.output ?? (outcome.erased
            ? "The text of this decision was erased. Its record remains."
            : "No answer was released.")}
        </p>
      )}
    </div>
  );
}
