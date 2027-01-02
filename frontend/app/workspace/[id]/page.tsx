"use client";

import { useEffect, useState, useCallback, use, useRef } from "react";
import { useRouter } from "next/navigation";
import { supabase } from "@/app/lib/supabase-client";
import { ApiError, apiClient } from "@/app/lib/api-client";

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface WorkspaceSummary {
  id: string;
  name: string;
}

interface FileRecord {
  id: string;
  workspace_id: string;
  filename: string;
  size_bytes: number;
  row_count: number | null;
  state: string;
  created_at: string;
}

interface CatalogColumn {
  id: string;
  name: string;
  data_type: string;
  nullable: boolean;
  sample_values: string | null;
}

interface CatalogTable {
  id: string;
  name: string;
  row_count: number | null;
  file_id: string;
  columns: CatalogColumn[];
}

interface KeyStatus {
  configured: boolean;
  model: string | null;
}

interface QueryResult {
  request_id?: string | null;
  columns: string[];
  rows: unknown[][];
  sql: string;
  confidence: number | null;
  repaired?: boolean;
  truncated?: boolean;
  max_returned_rows?: number | null;
  result_row_count?: number | null;
  history_truncated?: boolean;
  history_saved?: boolean;
  fallback?: boolean;
  message?: string;
}

interface QueryHistoryItem {
  request_id: string;
  question: string;
  sql: string;
  columns: string[];
  rows: unknown[][];
  confidence: number | null;
  repaired: boolean;
  truncated: boolean;
  max_returned_rows: number | null;
  result_row_count: number | null;
  history_truncated: boolean;
  created_at: string;
}

interface QueryHistoryListResponse {
  items: QueryHistoryItem[];
  has_more: boolean;
}

interface ChatMessage {
  id: string;
  question: string;
  result: QueryResult | null;
  error: string | null;
  loading: boolean;
  showSql: boolean;
  fromHistory?: boolean;
}

function createPendingMessageId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `pending-${crypto.randomUUID()}`;
  }
  return `pending-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function mapHistoryItemToMessage(item: QueryHistoryItem): ChatMessage {
  return {
    id: item.request_id,
    question: item.question,
    result: {
      request_id: item.request_id,
      columns: item.columns,
      rows: item.rows,
      sql: item.sql,
      confidence: item.confidence,
      repaired: item.repaired,
      truncated: item.truncated,
      max_returned_rows: item.max_returned_rows,
      result_row_count: item.result_row_count,
      history_truncated: item.history_truncated,
      history_saved: true,
    },
    error: null,
    loading: false,
    showSql: false,
    fromHistory: true,
  };
}

// ---------------------------------------------------------------------------
// Auth wrapper — isolates workspace & user state via keyed remount
// ---------------------------------------------------------------------------

export default function WorkspacePage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id: workspaceId } = use(params);
  const router = useRouter();

  const [activeUserId, setActiveUserId] = useState<string | null>(null);
  const activeUserIdRef = useRef<string | null>(null);

  const handleUnauthorized = useCallback(() => {
    activeUserIdRef.current = null;
    setActiveUserId(null);
    router.replace("/login");
  }, [router]);

  useEffect(() => {
    let active = true;
    supabase.auth
      .getSession()
      .then(({ data: { session } }) => {
        if (!active) return;
        const uid = session?.user?.id ?? null;
        if (!session || !uid) {
          activeUserIdRef.current = null;
          setActiveUserId(null);
          router.replace("/login");
          return;
        }
        activeUserIdRef.current = uid;
        setActiveUserId(uid);
      })
      .catch(() => {
        if (!active) return;
        activeUserIdRef.current = null;
        setActiveUserId(null);
        router.replace("/login");
      });

    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((event, session) => {
      if (!active) return;
      const nextUid = session?.user?.id ?? null;
      if (event === "SIGNED_OUT" || !session || !nextUid) {
        activeUserIdRef.current = null;
        setActiveUserId(null);
        router.replace("/login");
        return;
      }
      if (activeUserIdRef.current !== nextUid) {
        activeUserIdRef.current = nextUid;
        setActiveUserId(nextUid);
      }
    });

    return () => {
      active = false;
      subscription.unsubscribe();
    };
  }, [router]);

  // Never render blank workspace shell before authentication is verified.
  if (!activeUserId) {
    return (
      <div className="flex min-h-full flex-1 items-center justify-center">
        <div className="h-6 w-6 animate-spin rounded-full border-2 border-accent border-t-transparent" />
      </div>
    );
  }

  return (
    <WorkspaceContent
      key={`${activeUserId}:${workspaceId}`}
      workspaceId={workspaceId}
      onUnauthorized={handleUnauthorized}
    />
  );
}

// ---------------------------------------------------------------------------
// WorkspaceContent — freshly mounted per (userId, workspaceId)
// ---------------------------------------------------------------------------

function WorkspaceContent({
  workspaceId,
  onUnauthorized,
}: {
  workspaceId: string;
  onUnauthorized: () => void;
}) {
  const router = useRouter();
  const isValidWorkspaceUuid = UUID_RE.test(workspaceId);

  // Workspace access state
  const [workspaceName, setWorkspaceName] = useState<string>("Workspace");
  const [workspaceNotFound, setWorkspaceNotFound] = useState(!isValidWorkspaceUuid);
  const [loadError, setLoadError] = useState<string | null>(null);

  // Data state
  const [files, setFiles] = useState<FileRecord[]>([]);
  const [tables, setTables] = useState<CatalogTable[]>([]);
  const [selectedTableId, setSelectedTableId] = useState<string | null>(null);
  const [selectedTable, setSelectedTable] = useState<CatalogTable | null>(null);
  const [keyStatus, setKeyStatus] = useState<KeyStatus | null>(null);

  // UI state
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [loading, setLoading] = useState(isValidWorkspaceUuid);
  const [dragOver, setDragOver] = useState(false);

  // Chat & history state
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [hasMoreHistory, setHasMoreHistory] = useState(false);
  const [question, setQuestion] = useState("");
  const [querying, setQuerying] = useState(false);
  const chatEndRef = useRef<HTMLDivElement>(null);

  // Guards against stale async responses after unmount or manual retry
  const mountedRef = useRef<boolean>(true);
  const loadSeqRef = useRef<number>(0);
  const historySeqRef = useRef<number>(0);
  const shouldScrollToBottomRef = useRef<boolean>(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // ---------------------------------------------------------------------------
  // Data loading (decoupled from table selection & file uploads)
  // ---------------------------------------------------------------------------

  const fetchHistory = useCallback(async () => {
    const seq = ++historySeqRef.current;

    try {
      const res = await apiClient.get<QueryHistoryListResponse>(
        `/workspaces/${workspaceId}/query-history`
      );
      if (!mountedRef.current || historySeqRef.current !== seq) {
        return;
      }
      const restored = (res.items ?? []).map(mapHistoryItemToMessage);
      setHasMoreHistory(Boolean(res.has_more));
      setHistoryError(null);
      setMessages((prev) => {
        const restoredIds = new Set(restored.map((m) => m.id));
        const liveExtras = prev.filter(
          (m) => !m.fromHistory && !restoredIds.has(m.id)
        );
        return [...restored, ...liveExtras];
      });
    } catch (err) {
      if (!mountedRef.current || historySeqRef.current !== seq) {
        return;
      }
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized();
        return;
      }
      setHistoryError(
        err instanceof Error
          ? err.message
          : "Could not load saved query history."
      );
    } finally {
      if (mountedRef.current && historySeqRef.current === seq) {
        setHistoryLoading(false);
      }
    }
  }, [workspaceId, onUnauthorized]);

  const fetchWorkspaceData = useCallback(async () => {
    if (!isValidWorkspaceUuid) return;
    const seq = ++loadSeqRef.current;

    try {
      const workspacesRes = await apiClient.get<WorkspaceSummary[]>("/workspaces");
      if (!mountedRef.current || loadSeqRef.current !== seq) {
        return;
      }
      const matched = workspacesRes.find(
        (w) => w.id.toLowerCase() === workspaceId.toLowerCase()
      );
      if (!matched) {
        setWorkspaceNotFound(true);
        setLoading(false);
        return;
      }

      setWorkspaceNotFound(false);
      setWorkspaceName(matched.name);
      setHistoryLoading(true);
      setHistoryError(null);

      // Hydrate saved query history concurrently without blocking workspace metadata
      void fetchHistory();

      const [filesRes, tablesRes, keyRes] = await Promise.all([
        apiClient.get<FileRecord[]>(`/workspaces/${workspaceId}/files`),
        apiClient.get<CatalogTable[]>(`/workspaces/${workspaceId}/catalog/tables`),
        apiClient.get<KeyStatus>("/me/groq-key"),
      ]);
      if (!mountedRef.current || loadSeqRef.current !== seq) {
        return;
      }
      setFiles(filesRes);
      setTables(tablesRes);
      setKeyStatus(keyRes);
      setSelectedTableId((prev) =>
        prev && tablesRes.some((t) => t.id === prev)
          ? prev
          : (tablesRes[0]?.id ?? null)
      );
    } catch (err) {
      if (!mountedRef.current || loadSeqRef.current !== seq) {
        return;
      }
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized();
        return;
      }
      if (err instanceof ApiError && (err.status === 403 || err.status === 404)) {
        setWorkspaceNotFound(true);
        return;
      }
      setLoadError(
        err instanceof Error ? err.message : "Failed to load workspace data."
      );
    } finally {
      if (mountedRef.current && loadSeqRef.current === seq) {
        setLoading(false);
      }
    }
  }, [workspaceId, isValidWorkspaceUuid, fetchHistory, onUnauthorized]);

  const refreshFilesAndTables = useCallback(async () => {
    const [filesRes, tablesRes] = await Promise.all([
      apiClient.get<FileRecord[]>(`/workspaces/${workspaceId}/files`),
      apiClient.get<CatalogTable[]>(`/workspaces/${workspaceId}/catalog/tables`),
    ]);
    if (!mountedRef.current) {
      return;
    }
    setFiles(filesRes);
    setTables(tablesRes);
    setSelectedTableId((prev) =>
      prev && tablesRes.some((t) => t.id === prev)
        ? prev
        : (tablesRes[0]?.id ?? null)
    );
  }, [workspaceId]);

  // Initial workspace & history load on mount
  useEffect(() => {
    if (!isValidWorkspaceUuid) return;
    let cancelled = false;
    void Promise.resolve().then(() => {
      if (!cancelled) {
        void fetchWorkspaceData();
      }
    });
    return () => {
      cancelled = true;
      loadSeqRef.current += 1;
      historySeqRef.current += 1;
    };
  }, [isValidWorkspaceUuid, fetchWorkspaceData]);

  // Table schema preview fetch (strictly decoupled from history)
  useEffect(() => {
    if (workspaceNotFound || !selectedTableId) {
      return;
    }
    let cancelled = false;
    apiClient
      .get<CatalogTable>(`/workspaces/${workspaceId}/catalog/tables/${selectedTableId}`)
      .then((detail) => {
        if (cancelled || !mountedRef.current) {
          return;
        }
        setSelectedTable(detail);
      })
      .catch((err) => {
        if (cancelled || !mountedRef.current) {
          return;
        }
        if (err instanceof ApiError && err.status === 401) {
          onUnauthorized();
          return;
        }
        setSelectedTable(null);
      });

    return () => {
      cancelled = true;
    };
  }, [workspaceNotFound, workspaceId, selectedTableId, onUnauthorized]);

  // Auto-scroll only when the user submits a new question (not on initial history hydration)
  useEffect(() => {
    if (!shouldScrollToBottomRef.current) return;
    shouldScrollToBottomRef.current = false;
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  // ---------------------------------------------------------------------------
  // Upload handlers
  // ---------------------------------------------------------------------------

  async function handleUpload(file: File) {
    setUploading(true);
    setUploadError(null);
    try {
      await apiClient.uploadFile<FileRecord>(`/workspaces/${workspaceId}/files`, file);
      if (!mountedRef.current) return;
      await refreshFilesAndTables();
    } catch (err) {
      if (!mountedRef.current) return;
      setUploadError(err instanceof Error ? err.message : "Upload failed");
    } finally {
      if (mountedRef.current) {
        setUploading(false);
      }
    }
  }

  function handleFileInput(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (file) handleUpload(file);
    e.target.value = "";
  }

  function handleDrop(e: React.DragEvent) {
    e.preventDefault();
    setDragOver(false);
    const file = e.dataTransfer.files[0];
    if (file) handleUpload(file);
  }

  // ---------------------------------------------------------------------------
  // Chat / query handlers
  // ---------------------------------------------------------------------------

  async function handleQuery(e: React.FormEvent) {
    e.preventDefault();
    const q = question.trim();
    if (!q || !selectedTableId || querying) return;

    const pendingId = createPendingMessageId();
    const newMsg: ChatMessage = {
      id: pendingId,
      question: q,
      result: null,
      error: null,
      loading: true,
      showSql: false,
      fromHistory: false,
    };

    shouldScrollToBottomRef.current = true;
    setMessages((prev) => [...prev, newMsg]);
    setQuestion("");
    setQuerying(true);

    try {
      const data = await apiClient.post<QueryResult>(
        `/workspaces/${workspaceId}/query`,
        { question: q, table_id: selectedTableId }
      );
      if (!mountedRef.current) return;
      const canonicalId = data.request_id || pendingId;
      shouldScrollToBottomRef.current = true;
      setMessages((prev) => {
        const alreadyPresent =
          canonicalId !== pendingId && prev.some((m) => m.id === canonicalId);
        if (alreadyPresent) {
          return prev
            .filter((m) => m.id !== pendingId)
            .map((m) =>
              m.id === canonicalId
                ? { ...m, loading: false, result: data, fromHistory: false }
                : m
            );
        }
        return prev.map((m) =>
          m.id === pendingId
            ? {
                ...m,
                id: canonicalId,
                loading: false,
                result: data,
                fromHistory: false,
              }
            : m
        );
      });
    } catch (err) {
      if (!mountedRef.current) return;
      if (err instanceof ApiError && err.status === 401) {
        onUnauthorized();
        return;
      }
      const errMsg = err instanceof Error ? err.message : "Query failed";
      setMessages((prev) =>
        prev.map((m) =>
          m.id === pendingId ? { ...m, loading: false, error: errMsg } : m
        )
      );
    } finally {
      if (mountedRef.current) {
        setQuerying(false);
      }
    }
  }

  function toggleSql(id: string) {
    setMessages((prev) =>
      prev.map((m) => (m.id === id ? { ...m, showSql: !m.showSql } : m))
    );
  }

  // ---------------------------------------------------------------------------
  // Formatters
  // ---------------------------------------------------------------------------

  function formatBytes(bytes: number): string {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function parseSamples(sv: string | null): string[] {
    if (!sv) return [];
    try {
      const arr = JSON.parse(sv);
      return Array.isArray(arr) ? arr.map(String) : [];
    } catch { return []; }
  }

  const typeColor: Record<string, string> = {
    text: "text-emerald-400",
    integer: "text-blue-400",
    float: "text-cyan-400",
    boolean: "text-amber-400",
    datetime: "text-purple-400",
  };

  // ---------------------------------------------------------------------------
  // Render
  // ---------------------------------------------------------------------------

  return (
    <div className="flex min-h-full flex-col">
      {/* Header */}
      <header className="border-b border-border bg-surface/50 backdrop-blur-sm">
        <div className="mx-auto flex h-14 max-w-6xl items-center gap-4 px-6">
          <button
            onClick={() => router.push("/dashboard")}
            className="flex items-center gap-1.5 text-sm text-text-secondary hover:text-text-primary"
          >
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" className="shrink-0">
              <path d="M10 12L6 8l4-4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
            Back
          </button>
          <div className="h-4 w-px bg-border" />
          <h1 className="text-sm font-semibold text-text-primary">{workspaceName}</h1>
          <div className="ml-auto">
            <button
              onClick={() => router.push("/settings")}
              className="rounded-lg px-3 py-1.5 text-xs text-text-secondary hover:bg-surface-hover hover:text-text-primary"
            >
              Settings
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto w-full max-w-6xl flex-1 px-6 py-8">
        {loading ? (
          <div className="flex items-center justify-center py-20">
            <div className="h-6 w-6 animate-spin rounded-full border-2 border-accent border-t-transparent" />
          </div>
        ) : workspaceNotFound ? (
          <div className="mx-auto max-w-md rounded-2xl border border-error/30 bg-surface p-8 text-center">
            <h2 className="text-lg font-semibold text-text-primary">
              Workspace unavailable
            </h2>
            <p className="mt-2 text-sm text-text-secondary">
              This workspace does not exist or you do not have permission to access it.
            </p>
            <button
              onClick={() => router.replace("/dashboard")}
              className="mt-6 rounded-lg bg-accent px-5 py-2.5 text-sm font-medium text-white hover:bg-accent-hover"
            >
              Back to Dashboard
            </button>
          </div>
        ) : loadError ? (
          <div className="mx-auto max-w-md rounded-2xl border border-error/30 bg-surface p-8 text-center">
            <h2 className="text-lg font-semibold text-text-primary">
              Could not load workspace
            </h2>
            <p className="mt-2 text-sm text-error">{loadError}</p>
            <div className="mt-6 flex justify-center gap-3">
              <button
                onClick={() => {
                  setLoadError(null);
                  setLoading(true);
                  void fetchWorkspaceData();
                }}
                className="rounded-lg bg-accent px-4 py-2 text-sm font-medium text-white hover:bg-accent-hover"
              >
                Retry
              </button>
              <button
                onClick={() => router.push("/dashboard")}
                className="rounded-lg border border-border px-4 py-2 text-sm text-text-secondary hover:bg-surface-hover"
              >
                Dashboard
              </button>
            </div>
          </div>
        ) : (
          <>
            {/* ── Upload area ── */}
            <div
              className={`mb-8 rounded-2xl border-2 border-dashed p-8 text-center transition-colors ${
                dragOver ? "border-accent bg-accent-muted" : "border-border hover:border-accent/40"
              }`}
              onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
              onDragLeave={() => setDragOver(false)}
              onDrop={handleDrop}
            >
              <div className="mb-3 flex justify-center">
                <div className="flex h-12 w-12 items-center justify-center rounded-full bg-accent-muted">
                  {uploading ? (
                    <div className="h-5 w-5 animate-spin rounded-full border-2 border-accent border-t-transparent" />
                  ) : (
                    <svg width="20" height="20" viewBox="0 0 20 20" fill="none">
                      <path d="M10 14V3m0 0L6 7m4-4l4 4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" className="text-accent" />
                      <path d="M3 14v1a2 2 0 002 2h10a2 2 0 002-2v-1" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" className="text-accent" />
                    </svg>
                  )}
                </div>
              </div>
              <p className="text-sm font-medium text-text-primary">
                {uploading ? "Uploading..." : "Drop a CSV or Excel file here or"}
              </p>
              {!uploading && (
                <label className="mt-2 inline-block cursor-pointer rounded-lg bg-accent px-4 py-1.5 text-xs font-medium text-white hover:bg-accent-hover">
                  Browse files
                  <input type="file" accept=".csv,.xlsx" onChange={handleFileInput} className="hidden" />
                </label>
              )}
              <p className="mt-2 text-xs text-text-tertiary">CSV and Excel (.xlsx) files up to 5 MB</p>
            </div>

            {uploadError && (
              <div className="mb-6 rounded-lg border border-error/30 bg-error/10 px-4 py-3 text-sm text-error">
                {uploadError}
              </div>
            )}
            {/* ── Files + tables list ── */}
            {files.length > 0 && (
              <div className="mb-8">
                <h2 className="mb-4 text-sm font-semibold uppercase tracking-wider text-text-tertiary">
                  Uploaded Files
                </h2>
                <div className="space-y-3">
                  {files.map((f) => {
                    // All catalog_tables rows that belong to this file.
                    const fileTables = tables.filter((t) => t.file_id === f.id);
                    return (
                      <div key={f.id} className="overflow-hidden rounded-xl border border-border">
                        {/* File header row */}
                        <div className="flex items-center gap-4 border-b border-border bg-surface px-4 py-3">
                          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-accent-muted">
                            {f.filename.endsWith(".xlsx") ? (
                              <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                                <rect x="2" y="1" width="12" height="14" rx="1.5" stroke="currentColor" strokeWidth="1.2" className="text-accent" />
                                <path d="M5 5h6M5 8h6M5 11h4" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round" className="text-accent" />
                              </svg>
                            ) : (
                              <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                                <path d="M4 1h5.5L13 4.5V13a2 2 0 01-2 2H5a2 2 0 01-2-2V3a2 2 0 012-2z" stroke="currentColor" strokeWidth="1.2" className="text-accent" />
                              </svg>
                            )}
                          </div>
                          <div className="min-w-0 flex-1">
                            <p className="truncate text-sm font-medium text-text-primary">{f.filename}</p>
                            <p className="text-xs text-text-tertiary">
                              {formatBytes(f.size_bytes)}
                              {f.row_count != null && ` · ${f.row_count.toLocaleString()} rows total`}
                              {fileTables.length > 1 && ` · ${fileTables.length} sheets`}
                            </p>
                          </div>
                          <span className={`shrink-0 rounded-full px-2.5 py-0.5 text-xs font-medium ${
                            f.state === "READY" ? "bg-success/15 text-success"
                            : f.state === "FAILED" ? "bg-error/15 text-error"
                            : "bg-warning/15 text-warning"
                          }`}>
                            {f.state}
                          </span>
                        </div>

                        {/* Table/sheet rows — one per catalog_tables entry */}
                        {fileTables.length === 0 && f.state === "READY" && (
                          <div className="px-4 py-3 text-xs text-text-tertiary">Processing schema…</div>
                        )}
                        {fileTables.map((t) => (
                          <button
                            key={t.id}
                            id={`table-btn-${t.id}`}
                            onClick={() => setSelectedTableId(t.id)}
                            className={`flex w-full items-center gap-3 px-4 py-2.5 text-left transition-colors ${
                              selectedTableId === t.id
                                ? "bg-accent-muted text-accent"
                                : "hover:bg-surface-hover text-text-secondary"
                            } ${
                              fileTables.indexOf(t) < fileTables.length - 1
                                ? "border-b border-border/60"
                                : ""
                            }`}
                          >
                            {/* Sheet icon for Excel multi-sheet; table icon for CSV */}
                            {fileTables.length > 1 ? (
                              <svg width="14" height="14" viewBox="0 0 14 14" fill="none" className="ml-2 shrink-0 opacity-60">
                                <rect x="1" y="3" width="12" height="8" rx="1" stroke="currentColor" strokeWidth="1.2" />
                                <path d="M1 6h12" stroke="currentColor" strokeWidth="1.2" />
                                <path d="M5 3v8" stroke="currentColor" strokeWidth="1.2" />
                              </svg>
                            ) : (
                              <svg width="14" height="14" viewBox="0 0 14 14" fill="none" className="shrink-0 opacity-60">
                                <rect x="1" y="1" width="12" height="12" rx="1" stroke="currentColor" strokeWidth="1.2" />
                                <path d="M1 5h12M1 9h12M5 1v12" stroke="currentColor" strokeWidth="1.2" />
                              </svg>
                            )}
                            <span className="min-w-0 flex-1 truncate font-mono text-xs">
                              {t.name}
                            </span>
                            {t.row_count != null && (
                              <span className="shrink-0 text-xs opacity-60">
                                {t.row_count.toLocaleString()} rows
                              </span>
                            )}
                            {selectedTableId === t.id && (
                              <span className="ml-1 shrink-0 text-xs font-medium">← active</span>
                            )}
                          </button>
                        ))}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}

            {/* ── Schema preview ── */}
            {selectedTable && (
              <div className="mb-8">
                <h2 className="mb-4 text-sm font-semibold uppercase tracking-wider text-text-tertiary">
                  Schema Preview —{" "}
                  <span className="normal-case text-text-primary">{selectedTable.name}</span>
                  {selectedTable.row_count != null && (
                    <span className="ml-2 font-normal normal-case text-text-secondary">
                      ({selectedTable.row_count.toLocaleString()} rows)
                    </span>
                  )}
                </h2>
                <div className="overflow-hidden rounded-xl border border-border">
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="border-b border-border bg-surface">
                        {["Column","Type","Nullable","Sample Values"].map((h) => (
                          <th key={h} className="px-4 py-3 text-left text-xs font-semibold uppercase tracking-wider text-text-tertiary">
                            {h}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody>
                      {selectedTable.columns.map((col, i) => {
                        const samples = parseSamples(col.sample_values);
                        return (
                          <tr key={col.id} className={i % 2 === 0 ? "bg-background" : "bg-surface/30"}>
                            <td className="px-4 py-3 font-mono text-xs text-text-primary">{col.name}</td>
                            <td className="px-4 py-3">
                              <span className={`inline-block rounded-md bg-surface px-2 py-0.5 font-mono text-xs ${typeColor[col.data_type] ?? "text-text-secondary"}`}>
                                {col.data_type}
                              </span>
                            </td>
                            <td className="px-4 py-3 text-center">
                              {col.nullable
                                ? <span className="text-xs text-warning">yes</span>
                                : <span className="text-xs text-text-tertiary">no</span>}
                            </td>
                            <td className="px-4 py-3">
                              <div className="flex flex-wrap gap-1.5">
                                {samples.slice(0, 4).map((v, j) => (
                                  <span key={j} className="inline-block max-w-[140px] truncate rounded bg-surface px-2 py-0.5 font-mono text-xs text-text-secondary">
                                    {v}
                                  </span>
                                ))}
                                {samples.length > 4 && (
                                  <span className="text-xs text-text-tertiary">+{samples.length - 4}</span>
                                )}
                              </div>
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            )}

            {/* ── Chat & saved history interface ── */}
            {(tables.length > 0 || messages.length > 0 || historyLoading || historyError) && (
              <div>
                <h2 className="mb-4 text-sm font-semibold uppercase tracking-wider text-text-tertiary">
                  {tables.length > 0 ? "Ask a Question" : "Query History"}
                </h2>

                {/* Non-blocking history retrieval error */}
                {historyError && (
                  <div className="mb-4 flex items-center justify-between gap-3 rounded-xl border border-warning/30 bg-warning/5 px-4 py-3 text-xs text-warning">
                    <span>
                      Could not load saved query history ({historyError}). You can still ask new questions.
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        setHistoryLoading(true);
                        setHistoryError(null);
                        void fetchHistory();
                      }}
                      className="shrink-0 rounded-lg border border-warning/40 px-2.5 py-1 text-xs font-medium text-warning hover:bg-warning/10"
                    >
                      Retry
                    </button>
                  </div>
                )}

                {/* History loading indicator (non-blocking) */}
                {historyLoading && messages.length === 0 && (
                  <div className="mb-4 flex items-center gap-2 text-xs text-text-tertiary">
                    <div className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-accent border-t-transparent" />
                    Loading saved query history…
                  </div>
                )}

                {/* Notice when older saved history is not displayed */}
                {hasMoreHistory && (
                  <div className="mb-4 rounded-xl border border-border bg-surface/60 px-4 py-2.5 text-xs text-text-secondary">
                    Showing your most recent saved queries. Older history is not displayed.
                  </div>
                )}

                {/* Message thread — visible even without a Groq key or remaining tables */}
                {messages.length > 0 && (
                  <div className="mb-4 space-y-4">
                    {messages.map((msg) => (
                      <ChatCard
                        key={msg.id}
                        msg={msg}
                        onToggleSql={() => toggleSql(msg.id)}
                      />
                    ))}
                    <div ref={chatEndRef} />
                  </div>
                )}

                {/* New-query submission (gated by remaining tables & configured Groq key) */}
                {tables.length === 0 ? (
                  messages.length > 0 && (
                    <p className="text-xs text-text-tertiary">
                      Upload a CSV or Excel file above to ask new questions.
                    </p>
                  )
                ) : keyStatus && !keyStatus.configured ? (
                  <div className="rounded-xl border border-warning/30 bg-warning/5 px-6 py-5">
                    <p className="text-sm font-medium text-warning">No Groq API key configured</p>
                    <p className="mt-1 text-xs text-text-secondary">
                      Add your key in Settings to start querying your data with AI.
                    </p>
                    <button
                      onClick={() => router.push("/settings")}
                      className="mt-3 rounded-lg bg-accent px-4 py-2 text-xs font-medium text-white hover:bg-accent-hover"
                    >
                      Go to Settings →
                    </button>
                  </div>
                ) : (
                  <>
                    {/* Input form */}
                    <form
                      id="query-form"
                      onSubmit={handleQuery}
                      className="flex gap-3"
                    >
                      <input
                        id="question-input"
                        type="text"
                        value={question}
                        onChange={(e) => setQuestion(e.target.value)}
                        placeholder={
                          selectedTable
                            ? `Ask about ${selectedTable.name}… e.g. "total revenue by region"`
                            : "Select a dataset above, then ask a question…"
                        }
                        disabled={!selectedTableId || querying}
                        className="flex-1 rounded-xl border border-border bg-surface px-4 py-3 text-sm text-text-primary placeholder:text-text-tertiary focus:border-accent focus:outline-none focus:ring-1 focus:ring-accent disabled:opacity-50"
                        autoComplete="off"
                      />
                      <button
                        id="query-submit"
                        type="submit"
                        disabled={!selectedTableId || !question.trim() || querying}
                        className="flex items-center gap-2 rounded-xl bg-accent px-5 py-3 text-sm font-medium text-white hover:bg-accent-hover disabled:opacity-50"
                      >
                        {querying ? (
                          <div className="h-4 w-4 animate-spin rounded-full border-2 border-white border-t-transparent" />
                        ) : (
                          <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                            <path d="M2 8h12M10 4l4 4-4 4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
                          </svg>
                        )}
                        Ask
                      </button>
                    </form>
                    <p className="mt-2 text-xs text-text-tertiary">
                      Tip: be specific about column names for better results — e.g. &quot;SUM of price by category&quot;
                    </p>
                  </>
                )}
              </div>
            )}
          </>
        )}
      </main>
    </div>
  );
}

// ---------------------------------------------------------------------------
// ChatCard — individual message + result
// ---------------------------------------------------------------------------

function ChatCard({
  msg,
  onToggleSql,
}: {
  msg: ChatMessage;
  onToggleSql: () => void;
}) {
  return (
    <div className="rounded-xl border border-border bg-surface overflow-hidden">
      {/* Question row */}
      <div className="flex items-start gap-3 border-b border-border px-4 py-3">
        <div className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-accent-muted text-xs font-bold text-accent">
          Q
        </div>
        <p className="text-sm text-text-primary">{msg.question}</p>
      </div>

      {/* Answer */}
      <div className="px-4 py-4">
        {msg.loading ? (
          <div className="flex items-center gap-2 text-sm text-text-secondary">
            <div className="h-4 w-4 animate-spin rounded-full border-2 border-accent border-t-transparent" />
            Thinking…
          </div>
        ) : msg.error ? (
          <p className="text-sm text-error">{msg.error}</p>
        ) : msg.result?.fallback ? (
          <p className="text-sm text-warning">{msg.result.message}</p>
        ) : msg.result ? (
          (() => {
            const totalReturnedRows =
              msg.result.result_row_count ?? msg.result.rows.length;
            const isSavedPreviewTruncated =
              Boolean(msg.result.history_truncated) ||
              totalReturnedRows > msg.result.rows.length;
            const historyNotSaved =
              !msg.fromHistory && msg.result.history_saved === false;

            return (
              <>
                {/* Meta row */}
                <div className="mb-3 flex flex-wrap items-center gap-2.5">
                  {msg.result.repaired && (
                    <span className="rounded-full bg-warning/15 px-2.5 py-0.5 text-xs font-medium text-warning">
                      ⚡ Auto-repaired
                    </span>
                  )}
                  {msg.result.truncated && (
                    <span className="rounded-full bg-warning/15 px-2.5 py-0.5 text-xs font-medium text-warning">
                      Execution limit: truncated to{" "}
                      {(msg.result.max_returned_rows ?? totalReturnedRows).toLocaleString()} rows
                    </span>
                  )}
                  {isSavedPreviewTruncated && (
                    <span className="rounded-full bg-accent-muted px-2.5 py-0.5 text-xs font-medium text-accent">
                      Saved preview: {msg.result.rows.length.toLocaleString()} of{" "}
                      {totalReturnedRows.toLocaleString()} rows
                    </span>
                  )}
                  {historyNotSaved && (
                    <span className="rounded-full bg-warning/15 px-2.5 py-0.5 text-xs font-medium text-warning">
                      Not saved to history
                    </span>
                  )}
                  <span className="text-xs text-text-tertiary">
                    {totalReturnedRows.toLocaleString()} row{totalReturnedRows !== 1 ? "s" : ""}
                    {typeof msg.result.confidence === "number" && (
                      <>
                        {" · "}confidence {Math.round(msg.result.confidence * 100)}%
                      </>
                    )}
                  </span>
                  <button
                    onClick={onToggleSql}
                    className="ml-auto rounded-lg border border-border px-2.5 py-1 text-xs text-text-secondary hover:bg-surface-hover hover:text-text-primary"
                  >
                    {msg.showSql ? "Hide SQL" : "View SQL"}
                  </button>
                </div>

                {/* SQL panel */}
                {msg.showSql && (
                  <pre className="mb-3 overflow-x-auto rounded-lg bg-background p-3 font-mono text-xs text-text-secondary">
                    {msg.result.sql}
                  </pre>
                )}

                {/* Result table */}
                {msg.result.rows.length === 0 ? (
                  isSavedPreviewTruncated ? (
                    <p className="text-sm text-text-secondary">
                      Result rows were omitted from saved history due to size limits (
                      {totalReturnedRows.toLocaleString()} row
                      {totalReturnedRows !== 1 ? "s" : ""} returned).
                    </p>
                  ) : (
                    <p className="text-sm text-text-tertiary">No results returned.</p>
                  )
                ) : (
                  <div className="overflow-x-auto rounded-lg border border-border">
                    <table className="w-full text-sm">
                      <thead>
                        <tr className="border-b border-border bg-background">
                          {msg.result.columns.map((col, idx) => (
                            <th
                              key={`${col}-${idx}`}
                              className="px-3 py-2 text-left text-xs font-semibold uppercase tracking-wider text-text-tertiary whitespace-nowrap"
                            >
                              {col}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {msg.result.rows.slice(0, 200).map((row, i) => (
                          <tr key={i} className={i % 2 === 0 ? "bg-surface/20" : "bg-surface/40"}>
                            {(row as unknown[]).map((cell, j) => (
                              <td
                                key={j}
                                className="max-w-[240px] truncate px-3 py-2 font-mono text-xs text-text-primary"
                              >
                                {cell == null ? (
                                  <span className="text-text-tertiary">null</span>
                                ) : String(cell)}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                    {isSavedPreviewTruncated ? (
                      <p className="border-t border-border px-3 py-2 text-xs text-text-tertiary">
                        Saved preview showing first {msg.result.rows.length.toLocaleString()} of{" "}
                        {totalReturnedRows.toLocaleString()} returned rows
                      </p>
                    ) : (
                      msg.result.rows.length > 200 && (
                        <p className="border-t border-border px-3 py-2 text-xs text-text-tertiary">
                          Showing first 200 of {msg.result.rows.length.toLocaleString()} rows
                        </p>
                      )
                    )}
                  </div>
                )}
              </>
            );
          })()
        ) : null}
      </div>
    </div>
  );
}
