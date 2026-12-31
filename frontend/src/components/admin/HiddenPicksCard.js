import { useEffect, useState } from "react";
import axios from "axios";
import { toast } from "sonner";
import { EyeOff } from "lucide-react";
import { API } from "../../App";
import { Switch } from "../ui/switch";

const AUTH_HDR = () => ({ Authorization: `Bearer ${localStorage.getItem("ndaku_token") || ""}` });

export const HiddenPicksCard = () => {
  const [picks, setPicks] = useState(null);
  const [saving, setSaving] = useState(null);

  useEffect(() => {
    axios.get(`${API}/admin/hidden-picks`, { headers: AUTH_HDR() })
      .then((r) => setPicks(r.data.picks))
      .catch(() => toast.error("Could not load hidden picks"));
  }, []);

  const toggle = async (key, hidden) => {
    setSaving(key);
    try {
      const r = await axios.put(`${API}/admin/hidden-picks/${key}`, { hidden }, { headers: AUTH_HDR() });
      setPicks(r.data.picks);
      toast.success(hidden ? "Pick hidden across the platform" : "Pick shown again");
    } catch {
      toast.error("Could not save");
    } finally {
      setSaving(null);
    }
  };

  return (
    <section className="rounded-2xl border border-border bg-card/30 p-5 space-y-4" data-testid="hidden-picks-card">
      <div className="flex items-center gap-2">
        <EyeOff className="w-4 h-4" />
        <h2 className="font-bold text-base">Hidden picks</h2>
      </div>
      <p className="text-xs text-muted-foreground">
        A hidden pick is removed from predictions, slips, Gold picks, automatic bets and accuracy figures.
        Bets already placed keep their results.
      </p>
      <ul className="divide-y divide-border">
        {(picks || []).map((p) => (
          <li key={p.key} className="flex items-center justify-between py-3" data-testid={`hidden-pick-row-${p.key}`}>
            <div>
              <div className="text-sm font-semibold">{p.label}</div>
              <div className="text-xs text-muted-foreground" data-testid={`hidden-pick-status-${p.key}`}>
                {p.hidden ? "Hidden everywhere" : "Shown"}
              </div>
            </div>
            <label className="flex items-center gap-2 text-xs">
              Hide
              <Switch checked={p.hidden} disabled={saving === p.key}
                      onCheckedChange={(v) => toggle(p.key, v)}
                      data-testid={`hidden-pick-switch-${p.key}`} />
            </label>
          </li>
        ))}
      </ul>
    </section>
  );
};
