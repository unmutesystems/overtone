import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { api, ApiError } from "../api";
import type { UpdatesResponse } from "../types";
import { Markdown } from "./Markdown";
import { errorText, Icon } from "./shared";

export function versionLabel(version: string) {
  return version.startsWith("v") ? version : `v${version}`;
}

// Keep the upgrade alive in Dashboard even when the dialog is dismissed.
export function useReleaseNotes(build?: string | null) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<UpdatesResponse>();
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState<{ target: string; build?: string | null }>();
  const [restarting, setRestarting] = useState(false);
  const [timedOut, setTimedOut] = useState(false);

  const check = useCallback(async (refresh = false) => {
    setChecking(true);
    setError("");
    try {
      const result = await api.getUpdates(refresh);
      setData(result);
      const state = result.upgrade_state;
      if (result.upgrading || state.status === "running") {
        setRestarting(false);
        setTimedOut(false);
        setAttempt({ target: state.target_version || result.latest_version || "", build });
      } else if (state.status === "failed") {
        setError(state.message || "Upgrade failed.");
      }
    } catch (e) {
      setError(errorText(e));
    } finally {
      setChecking(false);
    }
  }, [build]);

  const show = useCallback(() => {
    setOpen(true);
    if (!attempt && !checking && !error) void check();
  }, [attempt, checking, check, error]);

  const upgrade = useCallback(async (targetVersion?: string) => {
    const target = targetVersion || data?.latest_version;
    if (!target || attempt || checking || data?.enabled === false) return;
    setError("");
    setRestarting(false);
    setTimedOut(false);
    setAttempt({ target, build });
    try {
      const state = await api.startUpgrade();
      if (state.status === "failed") {
        setError(state.message || "Upgrade failed.");
        setAttempt(undefined);
      } else if (state.target_version) {
        setAttempt({ target: state.target_version, build });
      }
    } catch (e) {
      // The daemon can exit before the POST response reaches the browser.
      if (e instanceof ApiError && ![502, 503, 504].includes(e.status)) {
        setError(e.message);
        setAttempt(undefined);
      } else {
        setRestarting(true);
      }
    }
  }, [attempt, build, checking, data]);

  useEffect(() => {
    if (!attempt) return;
    const { build, target } = attempt;
    let cancelled = false;
    let timer: number;
    const timeout = window.setTimeout(() => setTimedOut(true), 90000);
    async function poll() {
      try {
        const next = await api.getOverview(false);
        if (cancelled) return;
        const version = next.version || next.updates?.current_version;
        if ((target && version && versionLabel(version) === versionLabel(target)) ||
            (build && next.ui_build && build !== next.ui_build)) {
          window.location.reload();
          return;
        }
        const result = await api.getUpdates();
        if (cancelled) return;
        setData(result);
        const state = result.upgrade_state;
        if (state.status === "failed") {
          setError(state.message || "Upgrade failed.");
          setAttempt(undefined);
          return;
        }
        if (state.status === "succeeded") setRestarting(true);
        if (state.status === "running") setRestarting(false);
      } catch {
        if (!cancelled) setRestarting(true);
      }
      if (!cancelled) timer = window.setTimeout(poll, 2000);
    }
    timer = window.setTimeout(poll, 2000);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      window.clearTimeout(timeout);
    };
  }, [attempt]);

  const status = !attempt ? "" : restarting ? "Restarting Overtone…"
    : attempt.target ? `Updating to ${versionLabel(attempt.target)}…` : "Updating Overtone…";
  return { open, show, close: () => setOpen(false), data, checking, check, error, upgrade, status, timedOut };
}

type Releases = ReturnType<typeof useReleaseNotes>;

function ReleaseLink({ url }: { url?: string | null }) {
  return url && /^https:\/\//i.test(url)
    ? <a href={url} target="_blank" rel="noopener noreferrer">GitHub Release ↗</a>
    : null;
}

export function ReleaseNotesModal({ releases, version }: { releases: Releases; version: string }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const { close, check, checking, data, error, upgrade, status, timedOut } = releases;
  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    return () => node.close();
  }, []);

  const latest = data?.latest;
  const entries = data && latest ? [latest, ...data.releases.filter(r => r.version !== latest.version)] : data?.releases;
  const available = data?.update_available && data.latest_version;
  return (
    <dialog className="confirm release-dialog" ref={dialog} aria-labelledby="release-title"
      onCancel={close} onClick={e => { if (e.target === e.currentTarget) close(); }}>
      <div className="release-header">
        <h2 id="release-title">Release Notes</h2>
        <button className="btn btn-ghost icon-btn" aria-label="Close release notes" onClick={close}>
          <Icon name="close" />
        </button>
      </div>
      <div className="release-body">
        <div className="release-row">
          <span>Current version <strong className="mono">{versionLabel(data?.current_version || version)}</strong></span>
          <button className="btn btn-sm" disabled={checking || !!status} onClick={() => check(true)}>
            {checking ? "Checking…" : "Check for updates"}
          </button>
        </div>
        <div role="status">
          {status ? (
            <div className="release-row release-banner">
              <strong>{status}</strong>
              {timedOut && <span>Still waiting for the new version.</span>}
              <button className="btn btn-sm" onClick={() => window.location.reload()}>Reload</button>
            </div>
          ) : available ? (
            <div className="release-row release-banner">
              <button className="btn btn-primary" disabled={!data.enabled || checking} onClick={() => upgrade()}>
                Update to {versionLabel(available)}
              </button>
              <ReleaseLink url={data.release_url || latest?.release_url} />
            </div>
          ) : data?.enabled && !checking && !data.error && data.latest_version && (
            <p className="dim">Overtone is up to date.</p>
          )}
          {data && !data.enabled && <p>Updates are disabled on this daemon.</p>}
        </div>
        {!status && (error || data?.error) && <p className="release-error" role="alert">{error || data?.error}</p>}
        {entries?.map(entry => (
          <article key={entry.tag}>
            <div className="release-row">
              <h3>{versionLabel(entry.version)} {entry.version === latest?.version && <small>Latest</small>}</h3>
              {entry.published_at && <time className="dim" dateTime={entry.published_at}>{entry.published_at.slice(0, 10)}</time>}
              {(!available || entry.version !== latest?.version) && <ReleaseLink url={entry.release_url} />}
            </div>
            {entry.notes ? <Markdown source={entry.notes} /> : <p className="dim">No release notes provided.</p>}
          </article>
        ))}
        {!checking && entries?.length === 0 && <p className="dim">No release notes available.</p>}
      </div>
    </dialog>
  );
}
