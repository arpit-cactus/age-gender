"use client";

import React, { useState, useEffect, useCallback } from "react";
import { useRouter } from "next/navigation";
import {
  api,
  User,
  Camera,
  DetectionSnapshot,
  formatInAppTimezone,
  getDayBoundsInTimezone,
  getAppTimezone,
  DEFAULT_APP_TIMEZONE,
} from "@/lib/api";
import { Sidebar } from "@/components/Sidebar";
import { MobileMenuButton } from "@/components/MobileMenuButton";
import {
  Camera as CameraIcon,
  Trash2,
  ChevronLeft,
  ChevronRight,
  RefreshCw,
  X,
  Maximize2,
  Calendar,
  ChevronDown,
} from "lucide-react";

export default function SnapshotsPage() {
  const router = useRouter();
  const [currentUser, setCurrentUser] = useState<User | null>(null);
  const [cameras, setCameras] = useState<Camera[]>([]);

  // Filters
  const [selectedCameraId, setSelectedCameraId] = useState<number | null>(null);
  const [ageGroup, setAgeGroup] = useState<string>("");
  const [gender, setGender] = useState<string>("");
  const [dateRange, setDateRange] = useState<"today" | "yesterday" | "last7days" | "all">("today");

  // Pagination & Data
  const [page, setPage] = useState<number>(1);
  const limit = 24;
  const [total, setTotal] = useState<number>(0);
  const [totalPages, setTotalPages] = useState<number>(1);
  const [snapshots, setSnapshots] = useState<DetectionSnapshot[]>([]);
  const [isLoading, setIsLoading] = useState<boolean>(true);
  const [isRefreshing, setIsRefreshing] = useState<boolean>(false);

  // Lightbox
  const [previewSnap, setPreviewSnap] = useState<DetectionSnapshot | null>(null);

  // Timezone & polling
  const [appTimezone, setAppTimezoneState] = useState<string>(DEFAULT_APP_TIMEZONE);
  const [pollIntervalSec, setPollIntervalSec] = useState<number>(5);

  const getTimeBounds = useCallback(() => {
    const now = new Date();
    if (dateRange === "today") {
      const { startIso, endIso } = getDayBoundsInTimezone(0, appTimezone);
      return { from: startIso, to: endIso };
    } else if (dateRange === "yesterday") {
      const { startIso, endIso } = getDayBoundsInTimezone(1, appTimezone);
      return { from: startIso, to: endIso };
    } else if (dateRange === "last7days") {
      const start = new Date(now.getTime() - 7 * 24 * 3600 * 1000);
      return { from: start.toISOString(), to: now.toISOString() };
    }
    return { from: null, to: null };
  }, [dateRange, appTimezone]);

  useEffect(() => {
    setAppTimezoneState(getAppTimezone());
    async function init() {
      try {
        const user = await api.getMe();
        setCurrentUser(user);
        const cams = await api.getCameras();
        setCameras(cams);
        api
          .getSettings()
          .then((s) => {
            if (s?.timezone) setAppTimezoneState(s.timezone);
            if (s?.poll_interval_sec) setPollIntervalSec(s.poll_interval_sec);
          })
          .catch(() => {});
      } catch {
        router.push("/login");
      }
    }
    init();
  }, [router]);

  const loadSnapshots = useCallback(
    async (showSpinner = true) => {
      if (showSpinner) setIsLoading(true);
      setIsRefreshing(true);
      try {
        const { from, to } = getTimeBounds();
        const res = await api.getSnapshots({
          cameraId: selectedCameraId,
          ageGroup: ageGroup || null,
          gender: gender || null,
          fromTime: from,
          toTime: to,
          page,
          limit,
        });
        setSnapshots(res.items);
        setTotal(res.total);
        setTotalPages(res.total_pages);
      } catch (err) {
        console.error("Failed to load snapshots:", err);
      } finally {
        if (showSpinner) setIsLoading(false);
        setIsRefreshing(false);
      }
    },
    [selectedCameraId, ageGroup, gender, getTimeBounds, page]
  );

  useEffect(() => {
    loadSnapshots(true);
  }, [loadSnapshots]);

  useEffect(() => {
    if (dateRange !== "today" || page !== 1) return;
    const timer = setInterval(() => {
      loadSnapshots(false);
    }, pollIntervalSec * 1000);
    return () => clearInterval(timer);
  }, [dateRange, page, pollIntervalSec, loadSnapshots]);

  const handleDelete = async (id: number) => {
    try {
      await api.deleteSnapshot(id);
      if (previewSnap?.id === id) setPreviewSnap(null);
      loadSnapshots(false);
    } catch (err: any) {
      alert("Failed to delete snapshot: " + err.message);
    }
  };

  const handleClearAll = async () => {
    const label = selectedCameraId ? `camera #${selectedCameraId}` : "all cameras";
    if (!confirm(`Delete all captured snapshots for ${label}?`)) return;
    try {
      await api.clearSnapshots(selectedCameraId);
      setPreviewSnap(null);
      setPage(1);
      loadSnapshots(true);
    } catch (err: any) {
      alert("Failed to clear snapshots: " + err.message);
    }
  };

  const handleLogout = async () => {
    await api.logout();
    router.push("/login");
  };

  return (
    <div className="flex min-h-screen bg-slate-50">
      <Sidebar currentUser={currentUser} onLogout={handleLogout} />

      <div className="flex-1 flex flex-col min-w-0">
        <header className="h-16 bg-white border-b border-slate-200 px-4 sm:px-6 flex items-center justify-between sticky top-0 z-20">
          <div className="flex items-center gap-2 sm:gap-3 min-w-0">
            <MobileMenuButton />
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <h1 className="text-base sm:text-lg font-bold text-slate-900 tracking-tight truncate">
                  Detection Snapshots
                </h1>
                {dateRange === "today" && (
                  <span className="hidden sm:inline-flex items-center gap-1.5 px-2 py-0.5 rounded-md text-[11px] font-medium bg-emerald-50 text-emerald-700">
                    <span className="h-1.5 w-1.5 rounded-full bg-emerald-500 animate-pulse" />
                    Live
                  </span>
                )}
              </div>
              <p className="text-xs text-slate-400 truncate hidden sm:block">
                Annotated age & gender captures saved automatically when people are detected
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2 flex-shrink-0">
            <button
              type="button"
              onClick={() => loadSnapshots(false)}
              disabled={isRefreshing}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 text-xs font-medium transition-colors disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin text-indigo-600" : ""}`} />
              <span className="hidden sm:inline">Refresh</span>
            </button>
            {currentUser?.role === "admin" && total > 0 && (
              <button
                type="button"
                onClick={handleClearAll}
                className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg bg-rose-50 hover:bg-rose-100 border border-rose-200 text-rose-700 text-xs font-semibold transition-colors"
              >
                <Trash2 className="h-3.5 w-3.5" />
                <span className="hidden sm:inline">Clear</span>
              </button>
            )}
          </div>
        </header>

        <main className="w-full p-3.5 sm:p-6 lg:p-8 space-y-4 sm:space-y-6">
          {/* Filter Bar */}
          <div className="bg-white rounded-xl border border-slate-200/80 p-4 shadow-xs grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
            <div>
              <label className="block text-[11px] font-semibold text-slate-500 uppercase tracking-wider mb-1">
                Camera
              </label>
              <select
                value={selectedCameraId ?? ""}
                onChange={(e) => {
                  setSelectedCameraId(e.target.value ? Number(e.target.value) : null);
                  setPage(1);
                }}
                className="w-full h-9 px-3 text-xs font-medium bg-white border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-500/20 focus:border-indigo-500"
              >
                <option value="">All Cameras ({cameras.length})</option>
                {cameras.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name}
                  </option>
                ))}
              </select>
            </div>

            <div>
              <label className="block text-[11px] font-semibold text-slate-500 uppercase tracking-wider mb-1">
                Gender
              </label>
              <select
                value={gender}
                onChange={(e) => {
                  setGender(e.target.value);
                  setPage(1);
                }}
                className="w-full h-9 px-3 text-xs font-medium bg-white border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-500/20 focus:border-indigo-500"
              >
                <option value="">All Genders</option>
                <option value="male">Male</option>
                <option value="female">Female</option>
              </select>
            </div>

            <div>
              <label className="block text-[11px] font-semibold text-slate-500 uppercase tracking-wider mb-1">
                Age Group
              </label>
              <select
                value={ageGroup}
                onChange={(e) => {
                  setAgeGroup(e.target.value);
                  setPage(1);
                }}
                className="w-full h-9 px-3 text-xs font-medium bg-white border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-500/20 focus:border-indigo-500"
              >
                <option value="">All Age Groups</option>
                <option value="child">Child (0–12)</option>
                <option value="teen">Teen (13–19)</option>
                <option value="young_adult">Young Adult (20–35)</option>
                <option value="adult">Adult (36–50)</option>
                <option value="senior">Senior (51+)</option>
              </select>
            </div>

            <div>
              <label className="block text-[11px] font-semibold text-slate-500 uppercase tracking-wider mb-1">
                Date Range
              </label>
              <div className="relative">
                <Calendar className="h-3.5 w-3.5 text-slate-400 absolute left-2.5 top-2.5 pointer-events-none" />
                <select
                  value={dateRange}
                  onChange={(e) => {
                    setDateRange(e.target.value as any);
                    setPage(1);
                  }}
                  className="w-full h-9 pl-8 pr-7 text-xs font-medium bg-white border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-indigo-500/20 focus:border-indigo-500 appearance-none"
                >
                  <option value="today">Today (Live)</option>
                  <option value="yesterday">Yesterday</option>
                  <option value="last7days">Last 7 Days</option>
                  <option value="all">All Time</option>
                </select>
                <ChevronDown className="h-3.5 w-3.5 text-slate-400 absolute right-2.5 top-2.5 pointer-events-none" />
              </div>
            </div>
          </div>

          {/* Grid */}
          {isLoading ? (
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4 animate-pulse">
              {[1, 2, 3, 4, 5, 6, 7, 8].map((i) => (
                <div key={i} className="h-64 bg-slate-200 rounded-xl" />
              ))}
            </div>
          ) : snapshots.length === 0 ? (
            <div className="bg-white rounded-xl border border-slate-200/80 p-12 text-center max-w-lg mx-auto shadow-xs">
              <div className="h-12 w-12 rounded-xl bg-indigo-50 flex items-center justify-center mx-auto text-indigo-600 mb-4">
                <CameraIcon className="h-6 w-6" />
              </div>
              <h3 className="text-base font-bold text-slate-900">No detection snapshots yet</h3>
              <p className="text-xs text-slate-500 mt-1 leading-relaxed">
                Whenever the AI estimates a person&apos;s age and gender on a running camera stream, an annotated snapshot appears here automatically.
              </p>
            </div>
          ) : (
            <>
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-4">
                {snapshots.map((snap) => {
                  const isMale = snap.gender === "male";
                  const isFemale = snap.gender === "female";
                  const timeStr = formatInAppTimezone(
                    snap.captured_at,
                    {
                      hour: "2-digit",
                      minute: "2-digit",
                      second: "2-digit",
                      month: "short",
                      day: "numeric",
                    },
                    appTimezone
                  );

                  return (
                    <div
                      key={snap.id}
                      className="bg-white rounded-xl border border-slate-200/80 shadow-xs hover:shadow-md transition-all overflow-hidden flex flex-col"
                    >
                      <div
                        className="relative aspect-video bg-slate-900 cursor-pointer group overflow-hidden"
                        onClick={() => setPreviewSnap(snap)}
                      >
                        <img
                          src={api.getSnapshotImageUrl(snap.id)}
                          alt={`Detection #${snap.id}`}
                          className="w-full h-full object-cover group-hover:scale-[1.02] transition-transform duration-200"
                        />
                        <div className="absolute top-2 right-2 opacity-0 group-hover:opacity-100 transition-opacity bg-slate-900/75 text-white p-1.5 rounded-lg">
                          <Maximize2 className="h-3.5 w-3.5" />
                        </div>
                        <div className="absolute bottom-2 left-2 flex items-center gap-1.5">
                          <span
                            className={`px-2 py-0.5 rounded-md text-[11px] font-bold shadow-xs ${
                              isMale
                                ? "bg-blue-600 text-white"
                                : isFemale
                                ? "bg-pink-500 text-white"
                                : "bg-amber-400 text-slate-900"
                            }`}
                          >
                            {isMale ? "Male" : isFemale ? "Female" : "Unknown"}
                            {snap.age !== null && snap.age !== undefined ? `, ${snap.age} yrs` : ""}
                          </span>
                        </div>
                      </div>

                      <div className="p-3.5 flex items-center justify-between gap-2 text-xs">
                        <div className="min-w-0">
                          <p className="font-semibold text-slate-900 truncate">
                            {snap.camera_name || `Camera #${snap.camera_id}`}{" "}
                            <span className="font-mono text-[11px] text-slate-400">#{snap.track_id}</span>
                          </p>
                          <p className="text-[11px] text-slate-500 mt-0.5 truncate">
                            {timeStr} • {snap.age_group.replace("_", " ")}
                          </p>
                        </div>

                        {currentUser?.role === "admin" && (
                          <button
                            type="button"
                            onClick={() => handleDelete(snap.id)}
                            title="Delete snapshot"
                            className="p-1.5 text-slate-400 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors flex-shrink-0"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>

              {/* Pagination */}
              <div className="flex items-center justify-between bg-white rounded-xl border border-slate-200/80 px-4 py-3 text-xs text-slate-600">
                <span>
                  Showing page <strong>{page}</strong> of <strong>{totalPages}</strong> ({total} snapshots)
                </span>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={page <= 1}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-slate-200 hover:bg-slate-50 disabled:opacity-40"
                  >
                    <ChevronLeft className="h-3.5 w-3.5" />
                    Prev
                  </button>
                  <button
                    type="button"
                    disabled={page >= totalPages}
                    onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg border border-slate-200 hover:bg-slate-50 disabled:opacity-40"
                  >
                    Next
                    <ChevronRight className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
            </>
          )}
        </main>
      </div>

      {/* Lightbox Modal */}
      {previewSnap && (
        <div
          role="dialog"
          aria-modal="true"
          className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/85 backdrop-blur-xs p-4"
          onClick={(e) => {
            if (e.target === e.currentTarget) setPreviewSnap(null);
          }}
        >
          <div className="bg-slate-900 rounded-2xl max-w-4xl w-full overflow-hidden border border-slate-800 shadow-2xl">
            <div className="flex items-center justify-between px-4 py-3 border-b border-slate-800 text-xs text-slate-200">
              <div className="flex items-center gap-2.5">
                <span className="font-bold">
                  {previewSnap.camera_name || `Camera #${previewSnap.camera_id}`}
                </span>
                <span className="font-mono text-slate-400">Track #{previewSnap.track_id}</span>
                <span
                  className={`px-2 py-0.5 rounded-md text-[11px] font-bold ${
                    previewSnap.gender === "male"
                      ? "bg-blue-600 text-white"
                      : previewSnap.gender === "female"
                      ? "bg-pink-500 text-white"
                      : "bg-amber-400 text-slate-900"
                  }`}
                >
                  {previewSnap.gender.toUpperCase()}
                  {previewSnap.age ? ` • ${previewSnap.age} yrs` : ""}
                </span>
              </div>
              <button
                type="button"
                onClick={() => setPreviewSnap(null)}
                className="p-1.5 text-slate-400 hover:text-white rounded-lg hover:bg-slate-800"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            <div className="bg-black flex items-center justify-center max-h-[78vh]">
              <img
                src={api.getSnapshotImageUrl(previewSnap.id)}
                alt={`Snapshot #${previewSnap.id}`}
                className="max-h-[78vh] w-auto object-contain"
              />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
