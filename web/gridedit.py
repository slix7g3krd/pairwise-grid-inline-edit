"""表格行内编辑引擎。

围绕六个缺陷语义构建：

1. 提交按一次语义（ged_commit_once）：失焦与回车合并为同一次提交，
   传输层只被调用一次，重复触发走同一事务的幂等返回。
2. 行按稳定标识绑定（ged_row_identity）：编辑会话按业务主键 row_id
   绑定，不按渲染下标；滚动回收后草稿跟着数据行走，不串写到复用行。
3. 失败按原值回滚（ged_fail_rollback）：传输失败或校验失败都恢复
   进入编辑时的快照，非法值永远不写入权威存储。
4. 多行按独立事务（ged_row_txn）：每行一个事务号，过期响应被丢弃，
   不存在“最后提交覆盖前一行”。
5. 取消按脏标记清除（ged_dirty_clear）：Esc 丢弃草稿并清理脏标记，
   离开页面不再误报未保存。
6. 离开按待提交确认（ged_leave_confirm）：存在脏草稿或在途事务时
   阻止离开并返回待提交明细，干净状态放行。
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# 传输层与校验
# ---------------------------------------------------------------------------


class TransportError(RuntimeError):
    """模拟保存接口失败。"""


class Transport:
    """行保存接口。

    ``fail_ids`` 中的行保存时抛出 :class:`TransportError`，用于验证
    失败回滚与降级重试。
    """

    def __init__(self, fail_ids: Optional[Tuple[Any, ...]] = None) -> None:
        self.fail_ids = set(fail_ids or ())
        self.calls: List[Tuple[Any, str, Any]] = []

    def save(self, row_id: Any, column: str, value: Any) -> Dict[str, Any]:
        self.calls.append((row_id, column, value))
        if row_id in self.fail_ids:
            raise TransportError(f"row {row_id!r} save failed")
        return {"ok": True, "row_id": row_id, "column": column, "value": value}


def default_validator(column: str, value: Any) -> Optional[str]:
    """默认列校验，返回 None 表示通过，否则返回错误信息。"""
    if column == "age":
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            return "age 必须是正整数"
    if column == "name":
        if not isinstance(value, str) or not value.strip():
            return "name 不能为空"
    return None


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


# 哨兵：区分“未传 value”和“显式传 None”。
_MISSING = object()


@dataclass
class EditSession:
    """单个单元格的编辑会话（按 row_id + column 绑定）。"""

    row_id: Any
    column: str
    original: Any
    draft: Any
    dirty: bool = False
    txn: int = 0
    inflight: bool = False
    result: Optional[Dict[str, Any]] = None

    def snapshot(self) -> Dict[str, Any]:
        return {
            "row_id": self.row_id,
            "column": self.column,
            "original": self.original,
            "draft": self.draft,
            "dirty": self.dirty,
            "txn": self.txn,
            "inflight": self.inflight,
        }


@dataclass
class GridEditor:
    """行内编辑状态机。

    权威数据保存在 ``rows``（按稳定业务主键索引）；编辑草稿只存在于
    ``sessions``，提交成功后才写回 ``rows``，因此本地视图永远不会被
    非法值覆盖。
    """

    rows: Dict[Any, Dict[str, Any]]
    transport: Transport = field(default_factory=Transport)
    validator: Callable[[str, Any], Optional[str]] = field(
        default=default_validator
    )
    row_order: List[Any] = field(default_factory=list)
    sessions: Dict[Tuple[Any, str], EditSession] = field(default_factory=dict)
    events: List[Dict[str, Any]] = field(default_factory=list)
    retry_queue: List[Tuple[Any, str]] = field(default_factory=list)
    _txn_seq: itertools.count = field(default_factory=lambda: itertools.count(1))
    _clock: itertools.count = field(default_factory=lambda: itertools.count(1))

    # ----- 基础工具 -----------------------------------------------------

    def _tick(self) -> int:
        return next(self._clock)

    def _audit(self, kind: str, **payload: Any) -> Dict[str, Any]:
        event = {"seq": self._tick(), "kind": kind, **payload}
        self.events.append(event)
        return event

    def metrics(self) -> Dict[str, int]:
        inflight = sum(1 for s in self.sessions.values() if s.inflight)
        return {
            "transport_calls": len(self.transport.calls),
            "duplicate_commits": sum(
                1 for e in self.events if e["kind"] == "commit.dedup"
            ),
            "committed": sum(
                1 for e in self.events if e["kind"] == "commit.applied"
            ),
            "rolled_back": sum(
                1 for e in self.events if e["kind"] == "commit.rolled_back"
            ),
            "stale_txns": sum(
                1 for e in self.events if e["kind"] == "commit.stale"
            ),
            "cancelled": sum(
                1 for e in self.events if e["kind"] == "edit.cancel"
            ),
            "dirty_sessions": sum(1 for s in self.sessions.values() if s.dirty),
            "inflight_sessions": inflight,
            "retry_pending": len(self.retry_queue),
        }

    # ----- 进入编辑 / 草稿 ----------------------------------------------

    def begin_edit(self, row_id: Any, column: str) -> EditSession:
        """打开（或复用）编辑会话，快照进入时的原值。"""
        key = (row_id, column)
        if key in self.sessions:
            return self.sessions[key]
        if row_id not in self.rows:
            raise KeyError(f"未知行标识: {row_id!r}")
        original = self.rows[row_id][column]
        session = EditSession(
            row_id=row_id, column=column, original=original, draft=original
        )
        self.sessions[key] = session
        self._audit(
            "edit.begin", row_id=row_id, column=column, original=original
        )
        return session

    def set_draft(self, row_id: Any, column: str, value: Any) -> EditSession:
        """写入草稿；只动会话，不碰权威存储。"""
        session = self.begin_edit(row_id, column)
        session.draft = value
        session.dirty = value != session.original
        self._audit(
            "edit.draft",
            row_id=row_id,
            column=column,
            value=value,
            dirty=session.dirty,
        )
        return session

    # ----- 提交：一次语义 + 独立事务 + 失败回滚 --------------------------

    def request_commit(
        self, row_id: Any, column: str, value: Any = _MISSING
    ) -> Dict[str, Any]:
        """请求提交一次编辑（失焦、回车最终都汇聚到这里）。

        * 同一会话的重复触发直接幂等返回，传输层不会被调第二次；
        * 每次提交分配独立事务号，``apply_commit`` 拒绝过期事务；
        * 校验失败或传输失败都按进入编辑时的原值回滚。
        """
        session = self.begin_edit(row_id, column)
        if value is not _MISSING:
            self.set_draft(row_id, column, value)

        # 已有在途事务：失焦与回车同时触发时合并，不重复调接口。
        if session.inflight:
            self._audit(
                "commit.dedup", row_id=row_id, column=column, txn=session.txn
            )
            return {
                "ok": True,
                "dedup": True,
                "txn": session.txn,
                "row_id": row_id,
                "column": column,
            }
        # 已成功提交且草稿未再变化：重复触发幂等返回。
        # 注意：若用户在提交后又改出了新脏值，必须开新事务，否则旧
        # 事务的迟到响应无法被识别为过期。
        if (
            session.result is not None
            and session.result.get("ok")
            and not session.dirty
        ):
            self._audit(
                "commit.dedup", row_id=row_id, column=column, txn=session.txn
            )
            return dict(session.result, dedup=True)

        txn = next(self._txn_seq)
        session.txn = txn
        session.inflight = True

        error = self.validator(column, session.draft)
        if error is not None:
            # 非法值：不写存储，草稿回滚为原值，焦点可重新进入。
            session.draft = session.original
            session.dirty = False
            session.inflight = False
            self._audit(
                "commit.rolled_back",
                row_id=row_id,
                column=column,
                txn=txn,
                reason="invalid",
                error=error,
            )
            return {
                "ok": False,
                "txn": txn,
                "row_id": row_id,
                "column": column,
                "error": error,
                "rolled_back": True,
                "value": session.original,
            }

        try:
            response = self.transport.save(row_id, column, session.draft)
        except TransportError as exc:
            # 传输失败：原值回滚并入降级重试队列。
            session.draft = session.original
            session.dirty = False
            session.inflight = False
            entry = (row_id, column)
            if entry not in self.retry_queue:
                self.retry_queue.append(entry)
            self._audit(
                "commit.rolled_back",
                row_id=row_id,
                column=column,
                txn=txn,
                reason="transport",
                error=str(exc),
            )
            return {
                "ok": False,
                "txn": txn,
                "row_id": row_id,
                "column": column,
                "error": str(exc),
                "rolled_back": True,
                "retry_queued": True,
                "value": session.original,
            }

        result = self.apply_commit(row_id, column, txn, response)
        session.result = result
        return result

    def apply_commit(
        self,
        row_id: Any,
        column: str,
        txn: int,
        response: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """落盘事务响应；过期事务（行已产生更新事务）被拒绝。"""
        key = (row_id, column)
        session = self.sessions.get(key)
        if session is None:
            stale = {"ok": False, "stale": True, "txn": txn}
            self._audit("commit.stale", row_id=row_id, column=column, txn=txn)
            return stale
        if txn != session.txn:
            # 独立事务：迟到的旧响应不能覆盖新事务的结果。
            self._audit(
                "commit.stale",
                row_id=row_id,
                column=column,
                txn=txn,
                current_txn=session.txn,
            )
            return {"ok": False, "stale": True, "txn": txn, "kept": session.txn}

        value = session.draft
        self.rows[row_id][column] = value
        session.original = value
        session.dirty = False
        session.inflight = False
        if response is None:
            response = {"ok": True, "row_id": row_id, "column": column, "value": value}
        result = dict(response, ok=True, txn=txn, dedup=False)
        session.result = result
        entry = (row_id, column)
        if entry in self.retry_queue:
            self.retry_queue.remove(entry)
        self._audit(
            "commit.applied", row_id=row_id, column=column, txn=txn, value=value
        )
        return result

    # ----- 取消：Esc 清脏标记 -------------------------------------------

    def cancel_edit(self, row_id: Any, column: str) -> Dict[str, Any]:
        key = (row_id, column)
        session = self.sessions.pop(key, None)
        if session is None:
            self._audit("edit.cancel", row_id=row_id, column=column, noop=True)
            return {"ok": True, "cancelled": False, "row_id": row_id, "column": column}
        self._audit(
            "edit.cancel",
            row_id=row_id,
            column=column,
            had_dirty=session.dirty,
            txn=session.txn,
        )
        return {
            "ok": True,
            "cancelled": True,
            "row_id": row_id,
            "column": column,
            "restored": session.original,
            "dirty_cleared": True,
        }

    # ----- 离开页面：待提交确认 ------------------------------------------

    def pending_work(self) -> List[Dict[str, Any]]:
        return [
            s.snapshot()
            for s in self.sessions.values()
            if s.dirty or s.inflight
        ]

    def can_leave(self) -> bool:
        return not self.pending_work() and not self.retry_queue

    def request_leave(self) -> Dict[str, Any]:
        pending = self.pending_work()
        if not pending and not self.retry_queue:
            self._audit("leave.allowed")
            return {"allowed": True, "pending": []}
        self._audit(
            "leave.blocked",
            pending=len(pending),
            retry_pending=len(self.retry_queue),
        )
        return {
            "allowed": False,
            "pending": pending,
            "retry_pending": list(self.retry_queue),
            "message": "有未提交的编辑，确定离开吗？",
        }

    # ----- 渲染：按稳定标识输出 key，供虚拟列表回收复用 -------------------

    def render_rows(
        self, viewport_indices: Optional[List[int]] = None
    ) -> List[Dict[str, Any]]:
        """渲染视口内行；``key`` 始终是稳定 row_id 而非下标。

        滚动导致 DOM 行被回收复用时，编辑会话按 key 找回，草稿不会
        写到被复用的另一行上。
        """
        order = self.row_order or list(self.rows.keys())
        if viewport_indices is not None:
            order = [order[i] for i in viewport_indices if 0 <= i < len(order)]
        rendered: List[Dict[str, Any]] = []
        for index, row_id in enumerate(order):
            row = self.rows[row_id]
            cell_state: Dict[str, Any] = {}
            for column, value in row.items():
                session = self.sessions.get((row_id, column))
                cell_state[column] = {
                    "value": session.draft if session is not None else value,
                    "editing": session is not None,
                    "dirty": session.dirty if session is not None else False,
                }
            rendered.append(
                {
                    "key": row_id,
                    "row_id": row_id,
                    "index": index,
                    "cells": cell_state,
                }
            )
        return rendered

    # ----- 降级重试 ------------------------------------------------------

    def flush_retries(self) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for row_id, column in list(self.retry_queue):
            results.append(self.request_commit(row_id, column))
        return results

    # ----- 快照 / 确定性重放 ---------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        return {
            "rows": {k: dict(v) for k, v in self.rows.items()},
            "row_order": list(self.row_order),
            "sessions": {
                f"{key[0]}::{key[1]}": s.snapshot()
                for key, s in self.sessions.items()
            },
            "transport_calls": list(self.transport.calls),
            "retry_queue": [list(e) for e in self.retry_queue],
            "metrics": self.metrics(),
        }

    @classmethod
    def replay(
        cls,
        events: List[Dict[str, Any]],
        base: Optional["GridEditor"] = None,
        **kwargs: Any,
    ) -> "GridEditor":
        """按审计事件流重放，得到与原实例一致的状态。

        事件流只记录被编辑过的单元格，因此需要 ``base`` 提供编辑前的
        初始数据快照；未编辑的行与列从快照恢复，编辑过的单元格由事件
        重新推导。
        """
        if base is not None:
            initial_rows = {k: dict(v) for k, v in base.rows.items()}
            initial_order = list(base.row_order)
        else:
            initial_rows, initial_order = {}, []
        editor = cls(
            rows={k: dict(v) for k, v in initial_rows.items()},
            row_order=list(initial_order),
            **kwargs,
        )
        for event in events:
            kind = event["kind"]
            if kind == "edit.begin":
                editor._seed_row(event["row_id"], event["column"], event["original"])
                editor.begin_edit(event["row_id"], event["column"])
            elif kind == "edit.draft":
                editor._seed_row(event["row_id"], event["column"])
                editor.set_draft(event["row_id"], event["column"], event["value"])
            elif kind == "commit.applied":
                editor._seed_row(event["row_id"], event["column"])
                editor.begin_edit(event["row_id"], event["column"])
                editor.apply_commit(
                    event["row_id"], event["column"], event["txn"]
                )
                # apply_commit 从会话草稿落盘；重放下草稿来自 edit.draft。
                editor.rows[event["row_id"]][event["column"]] = event["value"]
                editor.sessions[
                    (event["row_id"], event["column"])
                ].original = event["value"]
            elif kind == "edit.cancel":
                if not event.get("noop"):
                    editor._seed_row(event["row_id"], event["column"])
                    editor.begin_edit(event["row_id"], event["column"])
                    editor.cancel_edit(event["row_id"], event["column"])
            # rolled_back / dedup / stale / leave.* 不改变权威状态，
            # 重放时自然由后续命令重新产生。
        return editor

    def _seed_row(
        self, row_id: Any, column: str, value: Any = None
    ) -> None:
        if row_id not in self.rows:
            self.rows[row_id] = {}
            self.row_order.append(row_id)
        self.rows[row_id].setdefault(column, value)


# ---------------------------------------------------------------------------
# 演示数据与实例适配
# ---------------------------------------------------------------------------


def build_gridedit(*args: Any) -> GridEditor:
    """构造一个带演示数据的编辑器（也可传入自定义 GridEditor）。"""
    for arg in args:
        if isinstance(arg, GridEditor):
            return arg
    rows = {
        1: {"name": "alice", "age": 30},
        2: {"name": "bob", "age": 25},
        3: {"name": "carol", "age": 41},
    }
    return GridEditor(rows=rows, row_order=[1, 2, 3])


def load_gridedit(*args: Any) -> Dict[str, Any]:
    """加载初始数据，返回编辑器与首屏渲染结果。"""
    editor = build_gridedit(*args)
    return {
        "editor": editor,
        "row_ids": list(editor.row_order),
        "viewport": editor.render_rows(),
    }


def _editor(*args: Any) -> GridEditor:
    for arg in args:
        if isinstance(arg, GridEditor):
            return arg
    return build_gridedit()


# ---------------------------------------------------------------------------
# 六个缺陷修复的语义入口
# ---------------------------------------------------------------------------


def ged_commit_once(*args: Any) -> Dict[str, Any]:
    """失焦与回车同时触发只产生一次接口调用。"""
    editor = _editor(*args)
    row_id, column = 1, "name"
    editor.begin_edit(row_id, column)
    editor.set_draft(row_id, column, "alice-renamed")
    before = len(editor.transport.calls)
    first = editor.request_commit(row_id, column)
    second = editor.request_commit(row_id, column)  # 回车/失焦重复触发
    third = editor.request_commit(row_id, column)
    calls = len(editor.transport.calls) - before
    return {
        "transport_calls": calls,
        "first": first,
        "repeat": [second, third],
        "single_submit": calls == 1
        and second.get("dedup")
        and third.get("dedup"),
        "stored_value": editor.rows[row_id][column],
    }


def ged_row_identity(*args: Any) -> Dict[str, Any]:
    """滚动回收复用渲染行时，草稿按稳定 row_id 绑定，不串写。"""
    editor = _editor(*args)
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-edit")
    # 视口从 [1,2,3] 滚到 [2,3,1]：同一 DOM 槽位换了数据行。
    before = editor.render_rows(viewport_indices=[0, 1, 2])
    after_scroll = editor.render_rows(viewport_indices=[2, 0, 1])
    slot_zero_before = before[0]
    slot_zero_after = after_scroll[0]
    reused_slot_switched_row = (
        slot_zero_before["row_id"] == 1 and slot_zero_after["row_id"] == 3
    )
    row_one = next(r for r in after_scroll if r["row_id"] == 1)
    draft_follows_row = row_one["cells"]["name"]["value"] == "alice-edit"
    row_three_clean = next(r for r in after_scroll if r["row_id"] == 3)
    no_cross_write = row_three_clean["cells"]["name"]["value"] == "carol"
    return {
        "keys": [r["key"] for r in after_scroll],
        "reused_slot_switched_row": reused_slot_switched_row,
        "draft_follows_row": draft_follows_row,
        "no_cross_write": no_cross_write,
        "bound_by": "row_id",
    }


def ged_fail_rollback(*args: Any) -> Dict[str, Any]:
    """传输失败与校验失败都按原值回滚，非法值不进权威存储。"""
    editor = GridEditor(
        rows={1: {"name": "alice", "age": 30}, 2: {"name": "bob", "age": 25}},
        row_order=[1, 2],
        transport=Transport(fail_ids=(1,)),
    )
    # 场景一：传输失败。
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-x")
    transport_result = editor.request_commit(1, "name")
    transport_rolled_back = (
        not transport_result["ok"]
        and transport_result["rolled_back"]
        and editor.rows[1]["name"] == "alice"
    )
    # 场景二：校验失败（age 必须为正整数）。
    editor.begin_edit(2, "age")
    editor.set_draft(2, "age", -7)
    invalid_result = editor.request_commit(2, "age")
    invalid_rolled_back = (
        not invalid_result["ok"]
        and invalid_result["rolled_back"]
        and editor.rows[2]["age"] == 25
    )
    return {
        "transport_result": transport_result,
        "invalid_result": invalid_result,
        "transport_rolled_back": transport_rolled_back,
        "invalid_rolled_back": invalid_rolled_back,
        "stored": {rid: dict(row) for rid, row in editor.rows.items()},
    }


def ged_row_txn(*args: Any) -> Dict[str, Any]:
    """多行并行提交各持独立事务，迟到响应不能覆盖新结果。"""
    editor = _editor(*args)
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-1")
    r1 = editor.request_commit(1, "name")
    txn1 = r1["txn"]

    editor.begin_edit(2, "name")
    editor.set_draft(2, "name", "bob-1")
    r2 = editor.request_commit(2, "name")
    txn2 = r2["txn"]

    independent = txn1 != txn2 and r1["ok"] and r2["ok"]
    both_persisted = (
        editor.rows[1]["name"] == "alice-1"
        and editor.rows[2]["name"] == "bob-1"
    )

    # 同一行再开一个新事务，随后旧事务的迟到响应必须被拒绝。
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-2")
    r3 = editor.request_commit(1, "name")
    stale = editor.apply_commit(1, "name", txn1)  # 模拟旧响应迟到
    stale_rejected = stale.get("stale") is True
    newest_wins = editor.rows[1]["name"] == "alice-2" and r3["ok"]

    # 不同行的事务互不干扰：行 2 的结果仍在。
    isolated = editor.rows[2]["name"] == "bob-1"
    return {
        "txns": [txn1, txn2, r3["txn"]],
        "independent": independent,
        "both_persisted": both_persisted,
        "stale_rejected": stale_rejected,
        "newest_wins": newest_wins,
        "cross_row_isolated": isolated,
    }


def ged_dirty_clear(*args: Any) -> Dict[str, Any]:
    """Esc 取消编辑：丢弃草稿、清脏标记，离开页面不再提示。"""
    editor = _editor(*args)
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-dirty")
    dirty_before = not editor.can_leave()
    blocked_before = editor.request_leave()["allowed"] is False
    cancel = editor.cancel_edit(1, "name")
    dirty_cleared = editor.can_leave()
    leave_after = editor.request_leave()
    value_untouched = editor.rows[1]["name"] == "alice"
    return {
        "dirty_before": dirty_before,
        "blocked_before": blocked_before,
        "cancel": cancel,
        "dirty_cleared": dirty_cleared,
        "leave_allowed_after": leave_after["allowed"],
        "value_untouched": value_untouched,
    }


def ged_leave_confirm(*args: Any) -> Dict[str, Any]:
    """存在脏草稿/在途事务/重试队列时阻止离开，并给出待提交明细。"""
    editor = _editor(*args)
    clean = editor.request_leave()

    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-pending")
    blocked = editor.request_leave()

    # 提交完脏内容后应自动放行。
    editor.request_commit(1, "name")
    after_commit = editor.request_leave()
    return {
        "clean_allowed": clean["allowed"],
        "blocked_when_dirty": blocked["allowed"] is False,
        "pending_detail": blocked["pending"],
        "message": blocked["message"],
        "allowed_after_commit": after_commit["allowed"],
    }


# ---------------------------------------------------------------------------
# 生命周期 / 质量保障入口
# ---------------------------------------------------------------------------


def render_gridedit(*args: Any) -> Dict[str, Any]:
    """渲染视口，行节点携带稳定 key。"""
    editor = _editor(*args)
    viewport = editor.render_rows()
    return {
        "viewport": viewport,
        "keys": [row["key"] for row in viewport],
        "stable_identity": all(
            row["key"] == row["row_id"] for row in viewport
        ),
    }


def validate_gridedit(*args: Any) -> Dict[str, Any]:
    """对候选值执行列校验，返回逐字段结果。"""
    editor = _editor(*args)
    candidates = [("name", ""), ("name", "dave"), ("age", 0), ("age", 33)]
    checks = [
        {
            "column": column,
            "value": value,
            "error": editor.validator(column, value),
            "valid": editor.validator(column, value) is None,
        }
        for column, value in candidates
    ]
    return {"checks": checks, "all_valid": all(c["valid"] for c in checks)}


def metrics_gridedit(*args: Any) -> Dict[str, Any]:
    """输出编辑过程指标。"""
    editor = _editor(*args)
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-m")
    editor.request_commit(1, "name")
    editor.request_commit(1, "name")  # 计一次重复触发
    return editor.metrics()


def audit_gridedit(*args: Any) -> Dict[str, Any]:
    """输出有序审计事件流。"""
    editor = _editor(*args)
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-a")
    editor.request_commit(1, "name")
    kinds = [event["kind"] for event in editor.events]
    return {
        "events": editor.events,
        "kinds": kinds,
        "ordered": kinds == ["edit.begin", "edit.draft", "commit.applied"],
        "seq_monotonic": [
            event["seq"] for event in editor.events
        ] == sorted(event["seq"] for event in editor.events),
    }


def fallback_gridedit(*args: Any) -> Dict[str, Any]:
    """传输失败进入重试队列，恢复后重放成功。"""
    editor = GridEditor(
        rows={1: {"name": "alice", "age": 30}},
        row_order=[1],
        transport=Transport(fail_ids=(1,)),
    )
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-f")
    failed = editor.request_commit(1, "name")
    queued = list(editor.retry_queue)
    blocked = editor.request_leave()["allowed"] is False

    # 模拟后端恢复：放行该行后冲刷重试队列。
    editor.transport.fail_ids.clear()
    flushed = editor.flush_retries()
    return {
        "first_failure": failed["ok"] is False and failed["retry_queued"],
        "retry_queued": queued == [(1, "name")],
        "leave_blocked_during_retry": blocked,
        "flush_succeeded": all(r["ok"] for r in flushed),
        "queue_drained": editor.retry_queue == [],
        "final_value": editor.rows[1]["name"],
    }


def determinism_gridedit(*args: Any) -> Dict[str, Any]:
    """同一事件流在全新实例上重放，状态与指标完全一致。"""
    base = build_gridedit(*args)
    editor = build_gridedit(*args)
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-d")
    editor.request_commit(1, "name")
    editor.begin_edit(2, "age")
    editor.set_draft(2, "age", 99)
    editor.cancel_edit(2, "age")

    replayed = GridEditor.replay(editor.events, base=base)
    same_rows = replayed.rows == editor.rows
    same_order = replayed.row_order == editor.row_order
    return {
        "deterministic": same_rows and same_order,
        "rows_match": same_rows,
        "order_match": same_order,
        "replayed_snapshot": replayed.snapshot()["rows"],
    }


def replay_gridedit(*args: Any) -> Dict[str, Any]:
    """重放审计事件流并回放一次提交，验证结果可复现。"""
    base = build_gridedit(*args)
    editor = build_gridedit(*args)
    editor.begin_edit(1, "name")
    editor.set_draft(1, "name", "alice-r")
    editor.request_commit(1, "name")
    replayed = GridEditor.replay(editor.events, base=base)
    replayed.begin_edit(1, "name")
    replayed.set_draft(1, "name", "alice-r2")
    again = replayed.request_commit(1, "name")
    return {
        "replayed": replayed.rows[1]["name"] == "alice-r",
        "recommit_ok": again["ok"],
        "final_value": replayed.rows[1]["name"],
        "event_count": len(editor.events),
    }
