import { leagueName } from "./leagues";
import { isIdleSports } from "./idleSports";
import { eventSchedule } from "./eventSchedule";
import { ScheduleCalendar, ScheduleViewToggle, useScheduleView } from "./ScheduleCalendar";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { overviewRead } from "./overviewRead";
import { createRoot } from "react-dom/client";
import { Clock3, Play, Plus, Radio, ShieldCheck, Tv } from "lucide-react";
import { commandId } from "./api";
import { Streams, streamAssignment, useStreamSelection } from "./Streams";
import type { StreamSummary } from "./types";
import { EntitlementStatus, entitlementConfirmed, type Entitlement } from "./EntitlementStatus";
import { LiveStreams } from "./LiveStreams";
import "./styles.css";

interface PublicEvent {
  source?: string;
  entitlement?: Entitlement | null;
  content_id: string;
  title: string;
  league: string;
  phase: string;
  kind: string;
  start_time: string;
  expected_end_time: string | null;
  state: string;
  active: boolean;
  scores: (number | null)[];
  playable: boolean;
  planned: boolean;
  viewing_option_count: number;
  teams: {
    key: string;
    name: string;
    city: string;
    full_name: string;
    abbreviation: string;
    logo_url: string | null;
  }[];
}
interface PublicOverview {
  device?: { id: string; name: string };
  device_id?: string;
  streams?: StreamSummary[];
  shared_plan?: boolean;
  now: string;
  revision: number;
  viewer: { name: string; guest: boolean };
  timezone: string;
  permissions: { play_now: boolean; add_to_plan: boolean };
  actions_message: string;
  now_playing: {
    event: PublicEvent | null;
    verified: boolean;
    simulated: boolean;
    switching: boolean;
  };
  events: PublicEvent[];
}

function EventDetails({
  event,
  when,
  timezone,
  onClose,
}: {
  event: PublicEvent;
  when: string;
  timezone: string;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    dialog.current?.showModal();
  }, []);
  return (
    <dialog
      ref={dialog}
      className="df-dialog df-public-details"
      aria-labelledby="public-event-title"
      onClose={onClose}
    >
      <div className="df-dialog-head">
        <h2 id="public-event-title">{event.title}</h2>
        <button className="df-button" onClick={() => dialog.current?.close()}>
          Close
        </button>
      </div>
      <p>
        {leagueName(event.league)} ·{" "}
        {event.phase === "unknown" ? event.kind : event.phase}
      </p>
      <p>{when}</p>
      {event.planned && <p>In watch plan</p>}
      <EntitlementStatus value={event.entitlement} timezone={timezone} details />
    </dialog>
  );
}

async function publicApi<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch("/api/public/v1" + path, {
    method: body ? "POST" : "GET",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
    signal,
  });
  if (!response.ok) {
    const value = await response.json().catch(() => null);
    throw new Error(
      typeof value?.detail === "string"
        ? value.detail
        : value?.detail?.message ||
            "Unable to load live coverage. Please try again.",
    );
  }
  return response.json();
}

function PublicApp() {
  const [deviceId, selectDevice] = useStreamSelection();
  return <PublicWorkspace deviceId={deviceId} selectDevice={selectDevice} />;
}

function PublicWorkspace({ deviceId, selectDevice }: {
  deviceId: string | null;
  selectDevice: (id: string) => void;
}) {
  const [scheduleView, setScheduleView] = useScheduleView();
  const [data, setData] = useState<PublicOverview | null>(null);
  const [tab, setTab] = useState("live");
  const [sport, setSport] = useState("all");
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [connected, setConnected] = useState(false);
  const [busy, setBusy] = useState(false);
  const [detailsId, setDetailsId] = useState<string | null>(null);
  const loading = useRef(0);
  const loadError = useRef("");
  const mounted = useRef(true);
  const submitting = useRef(false);
  // Device controls change, but independent browser viewing sessions stay mounted.
  const selection = useRef({ deviceId, generation: 0 });
  if (selection.current.deviceId !== deviceId) {
    selection.current = { deviceId, generation: selection.current.generation + 1 };
  }
  const generation = selection.current.generation;
  const deviceQuery = deviceId ? `?device_id=${encodeURIComponent(deviceId)}` : "";
  const reader = useMemo(() => overviewRead((signal) =>
    publicApi<PublicOverview>("/overview" + deviceQuery, undefined, signal)), [deviceQuery]);
  const load = useCallback(async () => {
    if (!mounted.current || generation !== selection.current.generation || submitting.current) return;
    const serial = ++loading.current;
    try {
      const next = await reader.read();
      if (mounted.current && generation === selection.current.generation && serial === loading.current) {
        setData(previous => previous && (previous.device?.id || previous.device_id) === (next.device?.id || next.device_id) && previous.revision > next.revision ? previous : next);
        setConnected(true);
        const previous = loadError.current;
        loadError.current = "";
        setError((current) => current === previous ? "" : current);
      }
    } catch (e) {
      if (mounted.current && generation === selection.current.generation && serial === loading.current) {
        setConnected(false);
        loadError.current = (e as Error).message;
        setError((e as Error).message);
      }
    }
  }, [reader, generation]);
  useEffect(() => {
    mounted.current = true;
    submitting.current = false;
    setBusy(false);
    setConnected(false);
    setError("");
    setNotice("");
    setDetailsId(null);
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      await load();
      if (!stopped) timer = setTimeout(() => void poll(), 5000);
    };
    void poll();
    return () => {
      stopped = true;
      mounted.current = false;
      reader.abort();
      clearTimeout(timer);
      ++loading.current;
    };
  }, [load, reader]);
  const request = async (event: PublicEvent, action: "add" | "play_now") => {
    if (!data || !connected || submitting.current ||
        (deviceId && (data.device?.id || data.device_id) !== deviceId)) return;
    const current = () => mounted.current && generation === selection.current.generation;
    submitting.current = true;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await publicApi("/watch-plan" + deviceQuery, {
        command_id: commandId(),
        expected_revision: data.revision,
        action,
        content_id: event.content_id,
      });
      if (!current()) return;
      setNotice(
        action === "add"
          ? `${event.title} added to the shared watch plan.`
          : `Play request saved for ${event.title}. Admin selections take priority.`,
      );
    } catch (e) {
      if (!current()) return;
      setError((e as Error).message);
    } finally {
      if (current()) {
        ++loading.current;
        reader.abort();
        try {
          const next = await publicApi<{ device_id: string; revision: number; planned: string[]; permissions: PublicOverview["permissions"] }>(
            "/interaction-state" + deviceQuery, undefined, AbortSignal.timeout(5000));
          if (current()) setData(previous => {
            if (!previous || (previous.device?.id || previous.device_id) !== next.device_id || previous.revision > next.revision) return previous;
            return { ...previous, revision: next.revision, permissions: next.permissions,
              events: previous.events.map(item => ({ ...item, planned: next.planned.includes(item.content_id) })) };
          });
        } catch (error) {
          if (current()) setError(previous => previous || (error as Error).message);
        } finally {
          if (current()) {
            setBusy(false);
            submitting.current = false;
            void load();
          }
        }
      }
    }
  };
  if (!data)
    return (
      <div id="df-app">
        <main className="df-public-main">
          <h1>Dillflix Live</h1>
          <p className="df-subtitle" role={error ? "alert" : "status"}>
            {error || "Loading live coverage…"}
          </p>
          {error && (
            <button className="df-button" onClick={() => void load()}>
              Try again
            </button>
          )}
        </main>
      </div>
    );

  const time = (value: string) => new Intl.DateTimeFormat(undefined, {
    hour: "numeric", minute: "2-digit", timeZone: data.timezone,
  }).format(new Date(value));
  const entitledEvents = data.events.filter(e => !isIdleSports(e) && e.entitlement?.status === "entitled");
  const filteredEvents = entitledEvents.filter(
    (e) =>
      e.active &&
      !["ended", "cancelled"].includes(e.state) &&
      (sport === "all" || e.league === sport) &&
      `${leagueName(e.league)} ${e.title} ${e.teams.map((t) => t.full_name).join(" ")}`
        .toLowerCase()
        .includes(query.toLowerCase()),
  );
  const liveEvents = filteredEvents.filter((e) => e.state === "live" || e.playable);
  const upcomingEvents = filteredEvents.filter((e) => e.state !== "live" && !e.playable);
  const visible = scheduleView === "calendar" ? filteredEvents : tab === "live" ? liveEvents : upcomingEvents;
  const now = data.now_playing;
  const streams = data.streams || [];
  const selected = data.device?.id || data.device_id || deviceId || streams[0]?.id || "";
  const selectedName = data.device?.name || streams.find((stream) => stream.id === selected)?.name;
  const details = data.events.find((event) => event.content_id === detailsId);
  const changingDevice = !!deviceId && selected !== deviceId;
  const disabled = busy || !connected || changingDevice;
  const card = (e: PublicEvent) => {
    const current =
      now.verified && now.event?.content_id === e.content_id;
    return (
      <article
        className={`df-event ${current ? "is-current" : ""}`}
        key={e.content_id}
        data-testid={`event-${e.content_id}`}
      >
        <div className="df-event-body">
          <div className="df-event-top">
            <span>{leagueName(e.league)}</span>
            <span>·</span>
            <span>{e.phase === "unknown" ? e.kind : e.phase}</span>
            <span
              className={`df-event-status ${e.state === "live" ? "df-live" : ""}`}
            >
              {e.state === "live"
                ? "Live"
                : ["scheduled", "unknown"].includes(e.state)
                  ? time(e.start_time)
                  : e.state}
            </span>
          </div>
          {e.teams.length ? (
            <div className="df-match">
              {e.teams.map((team, i) => (
                <div className="df-team" key={team.key}>
                  {team.logo_url ? (
                    <img
                      className="df-monogram"
                      src={team.logo_url}
                      alt=""
                      loading="lazy"
                      onError={(ev) => {
                        ev.currentTarget.style.display = "none";
                      }}
                    />
                  ) : (
                    <span className="df-monogram">
                      {team.abbreviation}
                    </span>
                  )}
                  <div className="df-team-text">
                    <small>{team.city}</small>
                    <strong>{team.name || team.full_name}</strong>
                  </div>
                  {e.state === "live" && e.scores[i] != null && (
                    <span className="df-score">{e.scores[i]}</span>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <div className="df-broadcast">
              <div className="df-broadcast-mark">
                <Tv />
              </div>
              <strong>{e.title}</strong>
            </div>
          )}
          <div className="df-event-meta">
            <Clock3 size={14} />
            <span>
              {eventSchedule(e.start_time, e.expected_end_time, data.timezone)}
            </span>
          </div>
          {data.shared_plan && streamAssignment(streams, e.content_id) && <p className="df-assignment">{streamAssignment(streams, e.content_id)}</p>}
        </div>
        <div className="df-event-footer df-public-event-footer">
          <div className="df-event-status">
          {(current || e.planned) && <span className="df-footnote">
            {e.planned ? <ShieldCheck size={15} /> : <Tv size={15} />}
            {current
              ? "Now playing"
              : "In watch plan"}
          </span>}
          </div>
          <div className="df-row df-public-actions">
            {(current || !entitlementConfirmed(e.entitlement)) && (
              <button
                className="df-button"
                onClick={() => setDetailsId(e.content_id)}
              >
                Details
              </button>
            )}
            {!e.planned && !current && entitlementConfirmed(e.entitlement) && (
              <button
                className="df-button"
                disabled={disabled || !data.permissions.add_to_plan || !!e.entitlement?.blocked}
                onClick={() => void request(e, "add")}
              >
                <Plus size={14} />
                Add to plan
              </button>
            )}
            {e.playable && !current && entitlementConfirmed(e.entitlement) && (
              <button
                className="df-button df-button-primary"
                disabled={disabled || !data.permissions.play_now || !!e.entitlement?.blocked}
                onClick={() => void request(e, "play_now")}
              >
                <Play size={14} />
                Play now
              </button>
            )}
          </div>
        </div>
      </article>
    );
  };
  return (
    <div id="df-app">
      <header className="df-header df-public-header">
        <div className="df-brand">
          dillflix<span> live</span>
        </div>
        <span className="df-footnote">
          {data.viewer.guest
            ? "Browsing as Guest"
            : `Signed in as ${data.viewer.name}`}
        </span>
      </header>
      <main className="df-public-main">
        <Streams streams={streams} selected={selected} select={selectDevice} events={data.events} publicView />
        {changingDevice && <p role="status">Loading {streams.find(stream => stream.id === deviceId)?.name || "stream"}…</p>}
        <section className="df-playing" aria-label="Now playing">
          <div className="df-playing-copy">
            <div className="df-playing-top">
              <Radio size={15} />
              <span>
                {now.event && !now.verified ? "Last observed" : "Now playing"}{streams.length > 1 && selectedName ? ` · ${selectedName}` : ""}
              </span>
              {now.event && (
                <span className="df-pill">
                  {now.verified
                    ? now.simulated
                      ? "Simulated live"
                      : "Live"
                    : "Unverified"}
                </span>
              )}
            </div>
            <h1 className="df-playing-title">
              {now.event?.title || "Waiting for live sports"}
            </h1>
            <p className="df-playing-detail">
              {now.switching
                ? "Switching coverage · waiting for playback confirmation"
                : now.event && isIdleSports(now.event)
                  ? "Sports from Prime Video while the schedule is idle"
                  : "Shared live coverage on Dillflix"}
            </p>
          </div>
        </section>
        <LiveStreams />
        <div className="df-title-row">
          <div>
            <div className="df-eyebrow">Watch together</div>
            <h1>What's on</h1>
            <p className="df-subtitle">{data.actions_message}</p>
          </div>
          <ScheduleViewToggle value={scheduleView} onChange={setScheduleView} />
        </div>
        {!connected && !changingDevice && (
          <div className="df-warning" role="status">
            Connection interrupted. Showing the last received schedule; actions
            are unavailable until reconnected.
          </div>
        )}
        {error && (
          <div className="df-toast error" role="alert">
            {error}
            <button className="df-button" onClick={() => setError("")}>
              Dismiss
            </button>
          </div>
        )}
        {notice && (
          <div className="df-toast" role="status">
            {notice}
          </div>
        )}
        {(!data.permissions.play_now || !data.permissions.add_to_plan) && (
          <p className="df-subtitle df-public-permissions">
            {!data.permissions.play_now &&
              "Play now is disabled by the admin. "}
            {!data.permissions.add_to_plan &&
              "Add to plan is disabled by the admin."}
          </p>
        )}
        <div className="df-toolbar">
          {scheduleView === "cards" && <div className="df-segmented">
            <button
              aria-pressed={tab === "live"}
              onClick={() => setTab("live")}
            >
              Live {liveEvents.length}
            </button>
            <button
              aria-pressed={tab === "upcoming"}
              onClick={() => setTab("upcoming")}
            >
              Upcoming {upcomingEvents.length}
            </button>
          </div>}
          <label className="df-search">
            <span className="df-screenreader">Find a team or event</span>
            <input
              type="search"
              placeholder="Find a team or event"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </label>
        </div>
        <div className="df-filters">
          {[
            "all",
            ...Array.from(
              new Set(entitledEvents.filter((e) => e.active).map((e) => e.league)),
            ).sort(),
          ].map((league) => (
            <button
              className="df-filter"
              key={league}
              aria-pressed={sport === league}
              onClick={() => setSport(league)}
            >
              {league === "all" ? "All sports" : leagueName(league)}
            </button>
          ))}
        </div>
        <div className="df-section-head">
          <h2>{scheduleView === "calendar" ? "Schedule" : tab === "live" ? "Live coverage" : "Coming up"}</h2>
          <span>{visible.length} events</span>
        </div>
        {scheduleView === "calendar" ? (
          <ScheduleCalendar events={visible} now={data.now || new Date().toISOString()} timeZone={data.timezone} renderEvent={card} isLive={e => e.state === "live"} />
        ) : visible.length ? (
          <div className="df-grid">
            {visible.map(card)}
          </div>
        ) : (
          <div className="df-empty">
            <h3>No events match</h3>
            <p>Try another sport or search, or check the upcoming schedule.</p>
            <button
              className="df-button"
              onClick={() => {
                setQuery("");
                setSport("all");
              }}
            >
              Clear filters
            </button>
          </div>
        )}
      </main>
      {details && (
        <EventDetails
          event={details}
          timezone={data.timezone}
          when={eventSchedule(details.start_time, details.expected_end_time, data.timezone)}
          onClose={() => setDetailsId(null)}
        />
      )}
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<PublicApp />);
