"use client";

import { useState } from "react";
import { CheckCircle2, Gavel, PencilLine, XCircle } from "lucide-react";
import { QueueItem, ReviewContent } from "@/lib/api";
import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { useToast } from "@/components/ui/use-toast";
import {
  Card, Citations, Empty, FailedChecks, Heading, Note, PanelProps, StatusBadge, inputClass, useLoad,
} from "./shared";

export function ReviewPanel({ api, onError }: PanelProps) {
  const queue = useLoad(api.queue, onError);
  const decided = useLoad(api.decided, onError);
  const [item, setItem] = useState<QueueItem | null>(null);
  const [content, setContent] = useState<ReviewContent | null>(null);

  const open = async (next: QueueItem) => {
    try {
      setContent(await api.open(next.decision_id));
      setItem(next);
    } catch (e) {
      onError(e);
      queue.reload();
    }
  };

  return (
    <div className="space-y-6">
      <Card>
        <Heading>Waiting for review ({queue.data?.length ?? 0}{queue.data?.length === 100 && "+"})</Heading>
        <p className="mb-3 text-xs text-slate-500">
          Opening an item shows the withheld answer and records that you read it.
        </p>
        {queue.data?.length === 0 && <Empty>No decisions are waiting.</Empty>}
        <div className="space-y-3">
          {queue.data?.map((e) => (
            <div key={e.decision_id} data-testid={`waiting-${e.decision_id}`}
              className="rounded-lg border border-white/10 bg-ink/40 p-3">
              <div className="flex flex-wrap items-center gap-3">
                <StatusBadge status={e.status} />
                <span className="text-xs text-slate-400">
                  {e.domain} · {e.risk_level} risk · asked by {e.requester_subject}
                </span>
                <code className="ml-auto text-[11px] text-slate-400">{e.decision_id.slice(0, 12)}</code>
              </div>
              <div className="mt-2"><FailedChecks checks={e.failed_checks} mandatory={e.human_review_required} /></div>
              <Button variant="outline" size="sm" className="mt-3" onClick={() => open(e)}>
                <Gavel className="h-3.5 w-3.5" /> Open
              </Button>
            </div>
          ))}
        </div>
        {item && content && (
          <ReviewDialog key={item.decision_id} api={api} onError={onError} item={item} content={content}
            onClose={() => { setItem(null); setContent(null); queue.reload(); decided.reload(); }} />
        )}
      </Card>
      <Card>
        <Heading>Decided</Heading>
        <p className="mb-3 text-xs text-slate-500">
          Reading a note is recorded too, because it can repeat what was withheld.
        </p>
        {decided.data?.length === 0 && <Empty>No decision has been reviewed.</Empty>}
        <div className="space-y-2">
          {decided.data?.map((e) => (
            <div key={e.decision_id} data-testid={`decided-${e.decision_id}`}
              className="flex flex-wrap items-center gap-3 rounded-lg border border-white/10 bg-ink/40 p-3">
              <StatusBadge status={e.status} />
              <span className="text-xs text-slate-400">
                {e.domain} · {e.risk_level} risk · {e.review_action} by {e.reviewer_subject}
              </span>
              <code className="text-[11px] text-slate-400">{e.decision_id.slice(0, 12)}</code>
              <div className="ml-auto"><Note api={api} onError={onError} id={e.decision_id} /></div>
            </div>
          ))}
        </div>
      </Card>
    </div>
  );
}

function ReviewDialog({ api, onError, item, content, onClose }:
  PanelProps & { item: QueueItem; content: ReviewContent; onClose: () => void }) {
  const [note, setNote] = useState("");
  const [correction, setCorrection] = useState("");
  const [saving, setSaving] = useState(false);
  const { toast } = useToast();

  const decide = async (decision: "approve" | "reject" | "override") => {
    setSaving(true);
    try {
      await api.review(item.decision_id, {
        decision,
        note: note.trim() || undefined,
        corrected_output: decision === "override" ? correction.trim() : undefined,
      });
      toast({
        title: `Review: ${decision}`, description: "Recorded in the ledger under your name.",
        tone: decision === "reject" ? "error" : "success",
      });
      onClose();
    } catch (e) {
      onError(e);
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>Review {item.decision_id.slice(0, 12)}</DialogTitle>
          <DialogDescription>
            {item.domain} · {item.risk_level} risk · asked by {item.requester_subject}. The original
            gate result stays in the ledger whatever you decide.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3 text-sm">
          <Passage title="Question" text={content.prompt} />
          <Passage title="Withheld answer" text={content.output} />
          <FailedChecks checks={content.failed_checks} mandatory={content.human_review_required} />
          {content.citations.length ? <Citations items={content.citations} /> :
            <p className="text-xs text-amber-300">The answer cites no evidence.</p>}
          <div className="space-y-1">
            <Label htmlFor="note">Note (optional)</Label>
            <textarea id="note" rows={2} value={note} maxLength={2000}
              onChange={(e) => setNote(e.target.value)} className={`${inputClass} resize-none`} />
          </div>
          <div className="space-y-1">
            <Label htmlFor="correction">Corrected answer, to release instead</Label>
            <textarea id="correction" rows={2} value={correction}
              onChange={(e) => setCorrection(e.target.value)} className={`${inputClass} resize-none`} />
          </div>
        </div>
        <div className="mt-4 flex flex-wrap justify-end gap-2">
          <Button variant="reject" size="sm" disabled={saving} onClick={() => decide("reject")}>
            <XCircle className="h-3.5 w-3.5" /> Reject
          </Button>
          <Button variant="outline" size="sm" disabled={saving || !correction.trim()}
            onClick={() => decide("override")}>
            <PencilLine className="h-3.5 w-3.5" /> Release correction
          </Button>
          <Button variant="approve" size="sm" disabled={saving || !!correction.trim()}
            onClick={() => decide("approve")}>
            <CheckCircle2 className="h-3.5 w-3.5" /> Approve
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  );
}

function Passage({ title, text }: { title: string; text: string }) {
  return (
    <div>
      <p className="text-[11px] uppercase tracking-wide text-slate-500">{title}</p>
      <p className="whitespace-pre-wrap rounded-lg bg-ink/60 p-3 text-slate-300">{text}</p>
    </div>
  );
}
