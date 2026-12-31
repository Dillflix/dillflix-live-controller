import { useEffect, useState } from "react";
import { api } from "./api";
import type { VPNPolicy } from "./types";

type Location = {
  id: string;
  city: string;
  country?: string;
  province?: string;
  server?: string;
  qualified: boolean;
  connectable?: boolean;
  routing_confirmed: boolean;
};
type Rule = VPNPolicy["locations"][number];
type Region = NonNullable<Rule["region"]>;

function region(v?: Location): Region | undefined {
  if (v?.country && v.province && v.city)
    return { country: v.country, province: v.province, city: v.city };
}

function key(v?: Region) {
  return (
    v &&
    [v.country, v.province, v.city]
      .map((s) =>
        s
          .normalize("NFKD")
          .replace(/\p{M}/gu, "")
          .trim()
          .toLowerCase()
          .replace(/\s+/g, " "),
      )
      .join("|")
  );
}

function status(v?: Location) {
  if (!v) return "Not installed on this stream";
  if (!v.routing_confirmed)
    return "Confirm app routing on this TV before switching";
  if (v.connectable ?? v.qualified) return "Available for automatic switching";
  return v.connectable === undefined
    ? "Update Prime Player to allow first-use switching"
    : "Managed networking is disabled in Prime Player";
}

function servers(row: Rule, locations: Location[]) {
  const anchor = locations.find((v) => v.id === row.target_id);
  const group = row.region ?? region(anchor);
  const members = locations.filter((v) =>
    group ? key(region(v)) === key(group) : v.id === row.target_id,
  );
  const host = (v: Location) =>
    v.server?.trim().toLowerCase().replace(/\.+$/, "") ?? "";
  const byName = new Map<string, Location>();
  for (const v of members) {
    const name = host(v);
    if (
      name &&
      (!byName.has(name) ||
        (v.routing_confirmed && (v.connectable ?? v.qualified)))
    )
      byName.set(name, v);
  }
  const names = [...byName.keys()].sort();
  if (anchor && byName.has(host(anchor))) names.unshift(host(anchor));
  return {
    group,
    members,
    byName,
    names: [...new Set([...(row.server_order ?? []), ...names])],
  };
}

const defaults: VPNPolicy = {
  enabled: false,
  locations: [],
  acquisition_timeout: 300,
  max_transitions: 4,
  access_ttl: 300,
};

export function VPNSettings({
  deviceId,
  value,
  save,
}: {
  deviceId: string;
  value?: VPNPolicy | null;
  save: (value: VPNPolicy) => void;
}) {
  const [draft, setDraft] = useState<VPNPolicy>(value || defaults);
  const [locations, setLocations] = useState<Location[]>([]);
  const [error, setError] = useState("");
  const saved = JSON.stringify(value || defaults);
  useEffect(() => {
    setDraft(JSON.parse(saved));
  }, [saved]);
  const refresh = () => {
    setError("");
    api<{ locations: Location[] }>(`/devices/${deviceId}/vpn-locations`)
      .then((v) => setLocations(v.locations))
      .catch((e) => setError(e.message));
  };
  useEffect(refresh, [deviceId]);
  // One location selector per region, even when each player uses its own IDs.
  const choices = locations.filter((v, i) => {
    const group = key(region(v));
    return (
      (!group || locations.findIndex((p) => key(region(p)) === group) === i) &&
      !draft.locations.some(
        (row) =>
          row.target_id === v.id ||
          (group && key(servers(row, locations).group) === group),
      )
    );
  });
  const update = (
    index: number,
    patch: Partial<VPNPolicy["locations"][number]>,
  ) =>
    setDraft({
      ...draft,
      locations: draft.locations.map((row, i) =>
        i === index ? { ...row, ...patch } : row,
      ),
    });
  return (
    <section
      className="df-panel df-spacer df-vpn"
      aria-label="VPN location policies"
    >
      <h2>VPN location policies</h2>
      <p>
        These rules are shared by all streams. Each stream uses its own paired
        VPN profiles. Availability below applies to the selected stream.
      </p>
      <p>
        Always try the current connection first. If no suitable feed is found,
        try servers in rank order within each matching location, then direct.
        Each switch interrupts playback. Newly installed servers follow ranked
        servers.
      </p>
      <label className="df-vpn-toggle">
        <input
          type="checkbox"
          checked={draft.enabled}
          onChange={(e) => setDraft({ ...draft, enabled: e.target.checked })}
        />{" "}
        Enable location fallback
      </label>
      <p>
        Rules match either team’s city. Events without a matching city can fall
        back only to direct. Providers and entitlement are checked again after
        each switch.
      </p>
      {error && <p role="alert">{error}</p>}
      <button className="df-button" type="button" onClick={refresh}>
        Refresh VPN locations
      </button>
      {draft.locations.map((row, index) => {
        const { group, members, byName, names } = servers(row, locations);
        const move = (from: number, to: number) => {
          const order = [...names];
          [order[from], order[to]] = [order[to], order[from]];
          update(index, { server_order: order, region: group });
        };
        return (
          <fieldset className="df-vpn-policy" key={index}>
            <legend>Location policy {index + 1}</legend>
            <label>
              VPN location{" "}
              <select
                aria-label={`VPN location ${index + 1}`}
                value={row.target_id}
                onChange={(e) => {
                  const v = locations.find((v) => v.id === e.target.value);
                  if (v)
                    update(index, {
                      target_id: v.id,
                      region: region(v),
                      server_order: [],
                    });
                }}
              >
                <option value={row.target_id}>
                  {group?.city || members[0]?.city || row.target_id} (
                  {row.target_id})
                </option>
                {choices.map((v) => (
                  <option key={v.id} value={v.id}>
                    {v.city} ({v.id})
                  </option>
                ))}
              </select>
            </label>
            {names.length ? (
              <>
                <strong>Server priority</strong>
                <ol className="df-vpn-servers">
                  {names.map((name, i) => (
                    <li key={name}>
                      <div>
                        <span>
                          <b>{name}</b>
                          <small>{status(byName.get(name))}</small>
                        </span>
                        <span>
                          <button
                            type="button"
                            className="df-button"
                            aria-label={`Move ${name} up`}
                            disabled={!i}
                            onClick={() => move(i, i - 1)}
                          >
                            ↑
                          </button>
                          <button
                            type="button"
                            className="df-button"
                            aria-label={`Move ${name} down`}
                            disabled={i === names.length - 1}
                            onClick={() => move(i, i + 1)}
                          >
                            ↓
                          </button>
                        </span>
                      </div>
                    </li>
                  ))}
                </ol>
                {!!row.server_order?.length && (
                  <button
                    type="button"
                    className="df-button"
                    onClick={() => update(index, { server_order: [] })}
                  >
                    Reset server order
                  </button>
                )}
                {byName.size < 2 && (
                  <p>
                    Install a second server for this location on this stream to
                    enable local fallback.
                  </p>
                )}
              </>
            ) : (
              <p>{status(members[0])}</p>
            )}
            <label>
              Permitted team cities (one per line)
              <textarea
                aria-label={`Permitted team cities ${index + 1}`}
                value={row.team_cities.join("\n")}
                onChange={(e) =>
                  update(index, { team_cities: e.target.value.split("\n") })
                }
              />
            </label>
            <button
              className="df-button"
              type="button"
              disabled={index === 0}
              onClick={() => {
                const rows = [...draft.locations];
                [rows[index - 1], rows[index]] = [rows[index], rows[index - 1]];
                setDraft({ ...draft, locations: rows });
              }}
            >
              Move earlier
            </button>
            <button
              className="df-button"
              type="button"
              onClick={() =>
                setDraft({
                  ...draft,
                  locations: draft.locations.filter((_, i) => i !== index),
                })
              }
            >
              Remove location policy
            </button>
          </fieldset>
        );
      })}
      <button
        className="df-button"
        type="button"
        disabled={draft.locations.length >= 32 || !choices.length}
        onClick={() => {
          const next = choices[0];
          if (next)
            setDraft({
              ...draft,
              locations: [
                ...draft.locations,
                {
                  target_id: next.id,
                  region: region(next),
                  team_cities: [next.city],
                },
              ],
            });
        }}
      >
        Add location policy
      </button>
      <p>
        Acquisition has a shared {Math.round(draft.acquisition_timeout / 60)}
        -minute deadline and at most {draft.max_transitions} switches. Upcoming
        feeds and uncertain launches do not trigger fallback.
      </p>
      <button
        className="df-button df-button-primary"
        type="button"
        onClick={() =>
          save({
            ...draft,
            locations: draft.locations.map((row) => ({
              ...row,
              region: servers(row, locations).group,
              team_cities: row.team_cities.map((c) => c.trim()).filter(Boolean),
            })),
          })
        }
      >
        Save VPN policies
      </button>
    </section>
  );
}
