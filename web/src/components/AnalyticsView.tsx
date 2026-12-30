import { useState } from "react";
import type { OverviewResponse } from "../types";
import { StoragePanel } from "./StoragePanel";
import { SubscriptionAuth } from "./SubscriptionAuth";
import { Tabs } from "./shared";

interface AnalyticsProps {
  overview: OverviewResponse;
  revision: number;
  modelRevision: number;
  refreshAuth: () => Promise<void>;
}

export function AnalyticsView(props: AnalyticsProps) {
  const [tab, setTab] = useState<"models" | "storage">("models");
  return (
    <div className="view">
      <Tabs
        label="Usage"
        value={tab}
        items={[
          { id: "models", label: "Quotas & Models", icon: "agents" },
          { id: "storage", label: "Storage", icon: "storage" },
        ]}
        onChange={setTab}
      />
      {tab === "models" ? <SubscriptionAuth {...props} /> : <StoragePanel />}
    </div>
  );
}
