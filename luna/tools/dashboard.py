"""Local status page (Streamlit). For Andres, not for Luna.

  streamlit run luna/tools/dashboard.py

Shows: service health, quant status, last 10 glass-box records, pending gate
requests, journal tails, the hypothesis registry. Read-only by construction.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Streamlit runs this file as a script, so make the repo importable.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from luna.core.config import PATHS  # noqa: E402
from luna.skills import gate, journal, registry_skill  # noqa: E402
from luna.skills._common import http_get, read_json  # noqa: E402
from luna.skills.where_are_we import service_states  # noqa: E402


def main() -> None:
    try:
        import streamlit as st
    except ImportError:
        print("streamlit is not installed. Run: pip install streamlit  then: streamlit run luna/tools/dashboard.py")
        return
    import pandas as pd

    st.set_page_config(page_title="Luna", layout="wide")
    st.title("Luna")

    st.subheader("Services")
    states = service_states()
    st.dataframe(pd.DataFrame(states) if states else pd.DataFrame({"note": ["no health files yet"]}),
                 use_container_width=True)

    left, right = st.columns(2)
    with left:
        st.subheader("Quant status")
        q, err = http_get("quant", "/quant/status")
        st.json(q) if q else st.warning(err)
        st.subheader("Pending approvals")
        p = gate.pending()
        st.dataframe(pd.DataFrame(p), use_container_width=True) if p else st.caption("none")
    with right:
        st.subheader("Last 10 records")
        recs = sorted(PATHS.records.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:10]
        for r in recs:
            with st.expander(r.name):
                st.json(read_json(r) or {})
        if not recs:
            st.caption("no records yet")

    st.subheader("Desks")
    d1, d2, d3 = st.columns(3)
    with d1:
        st.markdown("**Today**")
        try:
            from ..skills.calendar import day_plan
            plan = day_plan("today")
            st.caption(f"{len(plan.get('events', []))} events, {len(plan.get('deadlines_due', []))} due, "
                       f"{len(plan.get('collisions', []))} collisions, {len(plan.get('travel_flags', []))} travel flags")
            for e in plan.get("events", [])[:8]:
                st.text(f"{e.get('start', '')[-5:] if e.get('start') else 'all day'}  {e.get('title', '')}")
        except Exception as e:  # noqa: BLE001
            st.caption(f"calendar: {e}")
        st.markdown("**Email**")
        p = PATHS.data / "email" / "triage_latest.json"
        t = read_json(p) if p.exists() else None
        if t and t.get("error"):
            st.caption(f"email: {t['error']}")
        elif t and t.get("counts"):
            c = t["counts"]
            st.caption(f"{c.get('needs_reply', 0)} need a reply, {c.get('fyi', 0)} fyi, {c.get('junk', 0)} junk (as of {str(t.get('as_of', ''))[11:16]})")
        else:
            st.caption("no triage yet (needs IMAP_* in .env)")
    with d2:
        st.markdown("**Bills**")
        try:
            from ..skills.bills import recurring, renewals
            rec, ren = recurring(), renewals(30)
            st.caption(f"{rec['count']} recurring, ~${rec.get('monthly_equivalent', 0):,.0f}/mo; {ren['count']} renewals in 30d")
            for u in ren.get("upcoming", [])[:5]:
                st.text(f"{u['expected']}  {u['merchant']}  ${u['amount']:,.2f}{'  (annual)' if u['annual'] else ''}")
        except Exception as e:  # noqa: BLE001
            st.caption(f"bills: {e}")
        st.markdown("**Upkeep**")
        try:
            from ..skills.upkeep import due_upkeep, warranties_expiring
            du, w = due_upkeep(30), warranties_expiring(90)
            st.caption(f"{du.get('count', len(du.get('items', [])))} due, {w['count']} warranties expiring in 90d")
            for i in du.get("items", [])[:5]:
                st.text(f"{i.get('vehicle', '')}  {i.get('task', '')}  {i.get('reason', '')}")
        except Exception as e:  # noqa: BLE001
            st.caption(f"upkeep: {e}")
    with d3:
        st.markdown("**Training**")
        try:
            from ..skills.training import training_summary
            st.text(training_summary())
        except Exception as e:  # noqa: BLE001
            st.caption(f"training: {e}")
        st.markdown("**Deals**")
        try:
            from ..skills.deals import deal_list
            dl = deal_list()
            rows = dl.get("deals") or dl.get("items") or []
            for r in rows[:5]:
                st.text(f"{r.get('id', '')[:15]}  {r.get('kind', '')}  {r.get('verdict', '')}  {r.get('address', '')}")
            if not rows:
                st.caption("no deals screened yet")
        except Exception as e:  # noqa: BLE001
            st.caption(f"deals: {e}")
        st.markdown("**Backup / model doc**")
        try:
            from ..skills.backup import backup_status
            from ..skills.model_doc import model_doc_summary
            st.caption(backup_status()["note"])
            st.text(model_doc_summary())
        except Exception as e:  # noqa: BLE001
            st.caption(f"ops: {e}")

    st.subheader("Hypothesis registry")
    hyps = registry_skill.list_hypotheses()
    if hyps:
        st.dataframe(pd.DataFrame(hyps)[["id", "created", "name", "status", "horizon_days", "test_stat_min", "oos_end"]],
                     use_container_width=True)
    else:
        st.caption("empty")

    st.subheader("Journals (7 days)")
    for proj in journal.projects():
        with st.expander(proj):
            st.markdown(journal.read_journal(proj, days=7) or "_quiet_")


main()
