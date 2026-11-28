"""多步骤任务的统一进度。

把「第几步 / 共几步、每步状态与耗时」写进 jobs.progress_json，
这样任务运行中和结束后都能看出走到了哪一步，而不是只剩一坨业务计数。
"""
import time

# 内部结构字段：嵌套任务的进度向下透传时需要剥掉，避免覆盖外层的步骤信息
STEP_KEYS = ("steps", "step", "step_label", "step_index", "step_total",
             "finished", "failed_step", "elapsed")


def strip_steps(payload):
    if not isinstance(payload, dict):
        return {}
    return {k: v for k, v in payload.items() if k not in STEP_KEYS}


class StepTracker:
    """progress 可为 None（不需要展示进度时退化为空操作）。"""

    def __init__(self, progress, steps):
        self._fn = progress
        self.steps = [{"key": k, "label": label, "state": "pending", "detail": "", "seconds": 0}
                      for k, label in steps]
        self._t0 = time.time()
        self._step_t0 = None
        self._cur = None
        self._last = None

    @property
    def total(self):
        return len(self.steps)

    def _find(self, key):
        for i, s in enumerate(self.steps):
            if s["key"] == key:
                return i, s
        raise KeyError(key)

    def _close_current(self):
        if self._cur is None:
            return
        _, s = self._find(self._cur)
        if s["state"] == "running":
            s["state"] = "done"
            s["seconds"] = int(time.time() - (self._step_t0 or time.time()))
        self._cur = None

    def _emit(self, **extra):
        if not self._fn:
            return
        payload = {
            "steps": [dict(s) for s in self.steps],
            "step_total": self.total,
            "elapsed": int(time.time() - self._t0),
        }
        if self._cur is not None:
            i, s = self._find(self._cur)
            payload.update({"step": s["key"], "step_label": s["label"], "step_index": i + 1})
        elif self._last is not None:
            i, s = self._find(self._last)
            payload.update({"step": s["key"], "step_label": s["label"], "step_index": i + 1})
        payload.update(extra)
        self._fn(payload)

    def begin(self, key, detail="", **extra):
        """开始某一步：自动把上一步标记为完成。"""
        self._close_current()
        _, s = self._find(key)
        self._cur = key
        self._last = None
        self._step_t0 = time.time()
        s["state"] = "running"
        if detail:
            s["detail"] = detail
        self._emit(**extra)

    def update(self, **extra):
        """刷新当前步骤的细节（done/total/stats 等）。"""
        self._emit(**extra)

    def done(self, detail="", **extra):
        if self._cur is None:
            return
        key = self._cur
        _, s = self._find(key)
        s["state"] = "done"
        if detail:
            s["detail"] = detail
        s["seconds"] = int(time.time() - (self._step_t0 or time.time()))
        self._cur = None
        self._last = key
        self._emit(**extra)

    def skip(self, key, detail="未执行"):
        _, s = self._find(key)
        if s["state"] != "pending":
            return
        s["state"] = "skipped"
        s["detail"] = detail
        self._emit()

    def finish(self, **extra):
        self._close_current()
        for s in self.steps:
            if s["state"] == "pending":
                s["state"] = "skipped"
                s["detail"] = s["detail"] or "未执行"
        self._emit(finished=True, **extra)


def fail_snapshot(last, message=""):
    """任务失败时，把正在执行的那一步标成 failed，便于列表显示中断位置。"""
    d = dict(last or {})
    steps = d.get("steps")
    if not isinstance(steps, list):
        return d
    reason = (message or "").strip().splitlines()[0][:200] if message else ""
    for s in steps:
        if s.get("state") == "running":
            s["state"] = "failed"
            if reason:
                s["detail"] = reason
    d["steps"] = steps
    d["finished"] = True
    d["failed_step"] = d.get("step_label") or next(
        (s.get("label") for s in steps if s.get("state") == "failed"), "")
    d["step_index"] = d.get("step_index") or next(
        (i + 1 for i, s in enumerate(steps) if s.get("state") == "failed"), 0)
    d["step_total"] = d.get("step_total") or len(steps)
    return d
