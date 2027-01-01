"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { LogOut, ShieldCheck } from "lucide-react";
import { ApiError, DemoPerson, Me, apiFor, session } from "@/lib/api";
import { Button } from "@/components/ui/button";
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from "@/components/ui/select";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { AdminPanel } from "@/components/panels/admin";
import { AskPanel } from "@/components/panels/ask";
import { LedgerPanel } from "@/components/panels/ledger";
import { ReviewPanel } from "@/components/panels/review";
import { Card, Chip, Empty, Heading } from "@/components/panels/shared";

type State =
  | { kind: "loading" }
  | { kind: "signed_out"; demo: boolean; people: DemoPerson[] }
  | { kind: "signed_in"; me: Me; demo: boolean };

// Each tab needs one permission. Hiding a tab is a convenience: the API
// refuses the calls behind it either way.
const TABS = [
  { id: "ask", label: "Ask", permission: "completion:create" },
  { id: "review", label: "Review", permission: "review:decide" },
  { id: "ledger", label: "Ledger", permission: "ledger:read" },
  { id: "admin", label: "Administration", permission: "member:manage" },
];

export default function Dashboard() {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [tenantId, setTenantId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const info = await session.info();
      if (!info.signed_in) return setState({ kind: "signed_out", ...info });
      try {
        const me = await apiFor(null).me();
        setTenantId((current) =>
          me.tenants.some((t) => t.tenant_id === current) ? current : me.tenants[0]?.tenant_id ?? null);
        setState({ kind: "signed_in", me, demo: info.demo });
      } catch (e) {
        if (!(e instanceof ApiError) || e.status !== 401) throw e;
        setState({ kind: "signed_out", ...info });
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
      setState({ kind: "signed_out", demo: false, people: [] });
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const onError = useCallback((e: unknown) => {
    setError(e instanceof Error ? e.message : String(e));
    if (e instanceof ApiError && e.status === 401) load();
  }, [load]);

  const api = useMemo(() => apiFor(tenantId), [tenantId]);
  const act = (action: Promise<unknown>) => {
    setError(null);
    action.then(load).catch(onError);
  };

  const me = state.kind === "signed_in" ? state.me : null;
  const tenant = me?.tenants.find((t) => t.tenant_id === tenantId);
  const tabs = TABS.filter((t) => tenant?.permissions.includes(t.permission));

  return (
    <main className="mx-auto max-w-7xl px-6 py-8">
      <header className="mb-8 flex flex-wrap items-end justify-between gap-4">
        <div>
          <div className="flex items-center gap-2 text-accent">
            <ShieldCheck className="h-7 w-7" />
            <h1 className="text-2xl font-bold text-white">VerityGate</h1>
          </div>
          <p className="mt-1 text-sm text-slate-400">Route models. Verify evidence. Govern decisions.</p>
        </div>
        {me && (
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <Chip>{me.deployment_profile} profile</Chip>
            <Chip>{me.provider_mode === "mock" ? "mock provider" : "live providers"}</Chip>
            <Chip>{me.retrieval === "postgres" ? "hybrid retrieval" : "reference retrieval"}</Chip>
            {me.tenants.length > 1 ? (
              <Select value={tenantId ?? ""} onValueChange={setTenantId}>
                <SelectTrigger className="w-56" aria-label="Tenant"><SelectValue /></SelectTrigger>
                <SelectContent>
                  {me.tenants.map((t) => (
                    <SelectItem key={t.tenant_id} value={t.tenant_id}>{t.name}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            ) : <span className="text-slate-300">{tenant?.name}</span>}
            <span className="text-slate-300">
              {me.subject} <span className="text-slate-500">({tenant?.roles.join(", ") || "no role"})</span>
            </span>
            {state.kind === "signed_in" && state.demo && (
              <Button variant="outline" size="sm" onClick={() => act(session.signOut())}>
                <LogOut className="h-3.5 w-3.5" /> Switch person
              </Button>
            )}
          </div>
        )}
      </header>

      {error && (
        <div role="alert" className="mb-4 flex rounded-lg border border-rose-500/30 bg-rose-500/10 p-3 text-sm text-rose-300">
          <span>{error}</span>
          <button className="ml-auto pl-4 underline" onClick={() => setError(null)}>Dismiss</button>
        </div>
      )}

      {state.kind === "loading" && <Empty>Loading…</Empty>}
      {state.kind === "signed_out" && (
        <Card className="mx-auto max-w-2xl">
          <Heading>{state.demo ? "Choose a demo person" : "Sign in required"}</Heading>
          {state.demo ? (
            <>
              <p className="mb-4 text-sm text-slate-400">
                These people and their two companies are invented. Each signs in with a short-lived
                token from the demo issuer.
              </p>
              <div className="grid gap-2 sm:grid-cols-2">
                {state.people.map((p) => (
                  <button key={p.subject} onClick={() => act(session.signIn(p.subject))}
                    className="rounded-lg border border-white/10 bg-ink/40 p-3 text-left text-sm hover:border-accent">
                    <span className="font-medium text-white">{p.subject}</span>
                    {p.memberships.map((m) => (
                      <span key={m.tenant} className="block text-xs text-slate-400">
                        {m.roles.join(", ")} · {m.tenant.replace(" (synthetic)", "")}
                      </span>
                    ))}
                  </button>
                ))}
              </div>
            </>
          ) : (
            <p className="text-sm text-slate-400">
              This dashboard expects an identity-aware proxy in front of it that adds your access token.
            </p>
          )}
        </Card>
      )}

      {me && !tenant && <Empty>You are not a member of any company here.</Empty>}
      {me && tenant && (
        // A new key remounts everything, so nothing of the last tenant stays on screen.
        <Tabs key={`${me.subject}:${tenant.tenant_id}`} defaultValue={tabs[0]?.id}>
          <TabsList>
            {tabs.map((t) => <TabsTrigger key={t.id} value={t.id}>{t.label}</TabsTrigger>)}
          </TabsList>
          <TabsContent value="ask"><AskPanel api={api} onError={onError} domains={tenant.domains} /></TabsContent>
          <TabsContent value="review"><ReviewPanel api={api} onError={onError} /></TabsContent>
          <TabsContent value="ledger"><LedgerPanel api={api} onError={onError} /></TabsContent>
          <TabsContent value="admin">
            <AdminPanel api={api} onError={onError} domains={tenant.domains} />
          </TabsContent>
        </Tabs>
      )}

      <footer className="mt-10 border-t border-white/10 pt-6 text-center text-xs text-slate-500">
        Built &amp; designed by{" "}
        <a href="https://github.com/aida-solat" target="_blank" rel="noreferrer"
          className="font-medium text-slate-400 hover:text-accent">Deciwa</a>
      </footer>
    </main>
  );
}
