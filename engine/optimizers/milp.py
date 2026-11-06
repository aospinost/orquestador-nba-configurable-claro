"""MILP optimizer — the team's model (Orquestador NBA Configurable, J. Reina), solved with HiGHS.

Model (docs/metodologia.md), with every set, constant and rule read from the SolveInput:

    max  Σ_{i,p,c} (w_valor · SP_i^p · SC_i^c · VN_p + w_jer · N_p + B_i^{p,c}) · Z_i^{p,c}
    s.t. Σ_p Z_i^{p,c} ≤ M_c · Z_i^c                       activation + products per contact (R14)
         Z_i^c ≤ Σ_p Z_i^{p,c},  Z_i^{p,c} ≤ Z_i^c         a contact carries a product (tightens the LP)
         Σ_c Z_i^c ≤ min(canales_por_cliente, room_i)      one channel per client (R13), weekly cap (R15)
         Σ_c Z_i^{p,c} ≤ 1                                 only with several channels per client
         Σ_i Z_i^c ≤ K_c                                   channel capacity (R16)
         Σ_{c} Σ_{p ∈ T_i} Z_i^{p,c} ≥ Z_i^{c'}            only in jerarquia_estricta (T_i: best reachable rank)
         business constraints from config_restricciones   (linear quotas)
         Z_i^{p,c} = 0 where eligible/channel_ok/allowed is False   (R01–R12: masks, never created)
         Z ∈ {0, 1}

Reina's draft wrote R02–R12 as one row ``Z ≤ dummy`` per client; here those dummies are the rule
masks produced by ``rules.py`` (any rule added in the console lands there), so the variables simply
do not exist. Mathematically identical, and each removed pair keeps the ID of the rule that removed it.

Solution strategy:
* no quotas and one channel per client -> exact reduction to a transportation LP (``_solve_by_contacts``);
* otherwise LP relaxation (bound + duals) -> LP-and-fix -> branch and bound only if the gap is too big.

Duals ("precios sombra") come from the LP relaxation of the same model: the value of one more unit
of capacity per channel and of one more unit of each business constraint's limit.
"""
from __future__ import annotations

import time

import numpy as np
import pandas as pd

from engine.config_store import ALL, BusinessConstraint
from engine.optimizers.base import (ST_ASSIGNED, ST_INACTIVE, ST_NO_CAMPAIGN, ST_NO_CAPACITY, ST_NO_CHANNEL,
                                    ST_NOT_SELECTED, SolveInput, SolveResult, assemble_assignment, pair_values,
                                    register, unsupported_features)
from engine.optimizers.greedy import hierarchy_level

try:
    import highspy
except ImportError:  # pragma: no cover - highspy is pinned in requirements.txt
    highspy = None

INF = np.inf


def _pf(params: dict, key: str, default: float) -> float:
    raw = str(params.get(key, "") or "").strip().replace(",", ".")
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


class _Rows:
    """Accumulates sparse rows as triplets and pushes them to HiGHS in one call."""

    def __init__(self):
        self.r: list[np.ndarray] = []
        self.c: list[np.ndarray] = []
        self.v: list[np.ndarray] = []
        self.lo: list[np.ndarray] = []
        self.hi: list[np.ndarray] = []
        self.n = 0

    def add(self, rows: np.ndarray, cols: np.ndarray, vals: np.ndarray, lo, hi, count: int) -> np.ndarray:
        """Add ``count`` rows; ``rows`` are local (0..count-1). Returns their global indices."""
        self.r.append(np.asarray(rows, np.int64) + self.n)
        self.c.append(np.asarray(cols, np.int64))
        self.v.append(np.asarray(vals, float))
        self.lo.append(np.broadcast_to(np.asarray(lo, float), (count,)).copy())
        self.hi.append(np.broadcast_to(np.asarray(hi, float), (count,)).copy())
        idx = np.arange(self.n, self.n + count)
        self.n += count
        return idx

    def push(self, h) -> None:
        if not self.n:
            return
        r, c, v = (np.concatenate(a) for a in (self.r, self.c, self.v))
        # Merge repeated (row, col) entries (e.g. a % quota whose column is in numerator and base):
        # HiGHS rejects duplicates.
        key, inv = np.unique(r * (int(c.max()) + 1 if len(c) else 1) + c, return_inverse=True)
        v = np.bincount(inv, weights=v, minlength=len(key))
        first = np.zeros(len(key), np.int64)
        first[inv[::-1]] = np.arange(len(inv))[::-1]
        r, c = r[first], c[first]
        keep = v != 0
        r, c, v = r[keep], c[keep], v[keep]  # already sorted by (row, col) through np.unique
        starts = np.searchsorted(r, np.arange(self.n)).astype(np.int32)
        status = h.addRows(self.n, np.concatenate(self.lo), np.concatenate(self.hi), len(v), starts,
                           c.astype(np.int32), v)
        if status != highspy.HighsStatus.kOk:
            raise RuntimeError(f"HiGHS rechazó las restricciones del modelo ({status}).")


@register
class MilpOptimizer:
    name = "milp"
    label = "Optimización MILP"
    available = highspy is not None
    use_reduction = True  # exact shortcut (see _solve_by_contacts); tests switch it off to cross-check
    supports = {"reglas_duras", "reglas_blandas", "restricciones_negocio", "multicanal", "precios_sombra",
                "jerarquia_estricta"}

    # ------------------------------------------------------------------ model
    def solve(self, inp: SolveInput) -> SolveResult:
        if highspy is None:
            raise RuntimeError("El optimizador MILP necesita el paquete 'highspy' (ver requirements.txt).")
        t0 = time.perf_counter()
        n, P, C = inp.n, len(inp.campaigns), len(inp.channels)
        prm = inp.params
        w_val = _pf(prm, "objetivo.peso_valor", 1.0)
        w_jer = _pf(prm, "objetivo.peso_jerarquia", 0.0)
        log: list[str] = []

        # --- Z_i^{p,c}: only pairs that survive every hard rule (masks)
        mask = (inp.client_active[:, None, None] & inp.eligible[:, :, None] & inp.channel_ok[:, None, :]
                & inp.allowed[None, :, :])
        xi, xp, xc = (a.astype(np.int64) for a in np.nonzero(mask))
        nx = len(xi)
        value = inp.product_score[xi, xp] * inp.channel_score[xi, xc] * inp.business_value[xp]
        level = hierarchy_level(inp.hierarchy_rank) if P else np.zeros(0)
        cost_x = w_val * value + w_jer * level[xp] + inp.soft_bonus[xi, xp, xc]

        # --- Z_i^c: one per (client, channel) that has at least one Z_i^{p,c}
        xkey = xi * C + xc
        zkey, x2z = np.unique(xkey, return_inverse=True)
        zi, zc = zkey // C, zkey % C
        nz = len(zkey)
        z0 = nx
        log.append(f"Variables: {nx:,} Z_i^(p,c) y {nz:,} Z_i^c".replace(",", "."))

        room = np.full(n, inp.channels_per_client, np.int64)
        if inp.weekly_room is not None:
            room = np.minimum(room, inp.weekly_room.astype(np.int64))
        strict = prm.get("priorizacion.modo") == "jerarquia_estricta"
        one_channel = not nz or room[zi].max() <= 1
        if self.use_reduction and not inp.business_constraints and one_channel:
            return self._solve_by_contacts(inp, prm, xi, xp, xc, x2z, zi, zc, cost_x, strict, log, t0)

        rows = _Rows()
        aux_lo: list[float] = []      # continuous auxiliary columns (contact indicators for quotas)

        # R14 + activation: Σ_p x - M_c z ≤ 0   and   z - Σ_p x ≤ 0
        zr = np.arange(nz)
        mc = inp.max_products[zc].astype(float)
        rows.add(np.r_[x2z, zr], np.r_[np.arange(nx), z0 + zr], np.r_[np.ones(nx), -mc], -INF, 0.0, nz)
        rows.add(np.r_[zr, x2z], np.r_[z0 + zr, np.arange(nx)], np.r_[np.ones(nz), -np.ones(nx)], -INF, 0.0, nz)
        # Disaggregated link x ≤ z: implied by the two rows above for binaries, but it makes the LP
        # relaxation tight (without quotas it is a b-matching, i.e. integral), so HiGHS solves it at the
        # root and the shadow prices are meaningful.
        xr = np.arange(nx)
        rows.add(np.r_[xr, xr], np.r_[xr, z0 + x2z], np.r_[np.ones(nx), -np.ones(nx)], -INF, 0.0, nx)

        # R13 + R15: Σ_c z ≤ min(canales_por_cliente, weekly room)
        clients, zrow = np.unique(zi, return_inverse=True)
        if len(clients) and np.any(room[clients] < np.bincount(zrow)):
            rows.add(zrow, z0 + zr, np.ones(nz), -INF, room[clients].astype(float), len(clients))

        # With several channels per client, a campaign is offered at most once: Σ_c x_i^{p,c} ≤ 1
        # (not in the one-channel draft; the parrilla forbids a repeated campaign).
        if not one_channel:
            ip_key, ip_row = np.unique(xi * P + xp, return_inverse=True)
            if len(ip_key) < nx:
                rows.add(ip_row, np.arange(nx), np.ones(nx), -INF, 1.0, len(ip_key))

        # R16: Σ_i z ≤ K_c
        cap_rows = rows.add(zc, z0 + zr, np.ones(nz), -INF, inp.capacity.astype(float), C)

        # Strict hierarchy: whoever is contacted gets their best-ranked reachable campaign.
        # TODO(J. Reina): modelling decision. "Reachable" = has at least one Z_i^{p,c}; ties share the top.
        if strict and nx:
            rank_x = inp.hierarchy_rank[xp]
            best = np.full(n, INF)
            np.minimum.at(best, xi, rank_x)
            top = rank_x == best[xi]
            # for every z_i^{c'}: Σ_{c} Σ_{p ∈ top_i} x_i^{p,c} - z_i^{c'} ≥ 0
            ti = xi[top]
            tx = np.nonzero(top)[0]
            # rows = one per z; each row gets all top x of its client
            order = np.argsort(ti, kind="stable")
            ti, tx = ti[order], tx[order]
            lo_ptr = np.searchsorted(ti, zi, "left")
            hi_ptr = np.searchsorted(ti, zi, "right")
            cnt = hi_ptr - lo_ptr
            r_idx = np.repeat(zr, cnt)
            offs = np.arange(cnt.sum()) - np.repeat(np.cumsum(cnt) - cnt, cnt)
            cols = tx[np.repeat(lo_ptr, cnt) + offs]
            rows.add(np.r_[r_idx, zr], np.r_[cols, z0 + zr], np.r_[np.ones(len(cols)), -np.ones(nz)],
                     0.0, INF, nz)

        # Business constraints (config_restricciones)
        n_aux = 0

        def new_aux(count: int) -> np.ndarray:
            nonlocal n_aux
            idx = np.arange(z0 + nz + n_aux, z0 + nz + n_aux + count)
            n_aux += count
            aux_lo.extend([0.0] * count)
            return idx

        def x_filter(b: BusinessConstraint, campaigns: bool) -> tuple[np.ndarray, bool]:
            """Mask over x for the constraint's scope (mirrors metrics._filter_pairs), and whether it
            depends on the campaign (then contacts need an auxiliary indicator)."""
            m = np.ones(nx, bool)
            per_pair = False
            if campaigns and ALL not in b.campanas:
                idx = [inp.campaigns.index(c) for c in b.campanas if c in inp.campaigns]
                m &= np.isin(xp, idx)
                per_pair = True
            if ALL not in b.canales:
                idx = [inp.channels.index(c) for c in b.canales if c in inp.channels]
                m &= np.isin(xc, idx)
            if b.segmento:
                seg = inp.constants.get(b.segmento)
                if seg is not None:
                    seg = np.asarray(seg)
                    if seg.ndim == 2:
                        m &= seg[xi, xp].astype(bool)
                        per_pair = True
                    else:
                        m &= seg[xi].astype(bool)
            return m, per_pair

        def measure(b: BusinessConstraint, m: np.ndarray, per_pair: bool) -> tuple[np.ndarray, np.ndarray]:
            """(columns, coefficients) of the constraint's metric over the x in ``m``."""
            if b.metrica == "productos":
                return np.nonzero(m)[0], np.ones(int(m.sum()))
            if b.metrica == "valor":
                sel = np.nonzero(m)[0]
                return sel, value[sel]
            # contactos: distinct (client, channel) with at least one x in scope
            sel = np.nonzero(m)[0]
            zs = np.unique(x2z[sel])
            if not per_pair and len(zs) and np.array_equal(np.bincount(x2z[sel], minlength=nz)[zs],
                                                           np.bincount(x2z, minlength=nz)[zs]):
                return z0 + zs, np.ones(len(zs))
            # y_k ∈ [0,1]:  y ≥ x (each x in scope)  and  y ≤ Σ x in scope   ->  y = OR(x)
            y = new_aux(len(zs))
            loc = np.searchsorted(zs, x2z[sel])
            k = len(sel)
            rows.add(np.r_[np.arange(k), np.arange(k)], np.r_[sel, y[loc]], np.r_[np.ones(k), -np.ones(k)],
                     -INF, 0.0, k)
            rows.add(np.r_[np.arange(len(zs)), loc], np.r_[y, sel], np.r_[np.ones(len(zs)), -np.ones(k)],
                     -INF, 0.0, len(zs))
            return y, np.ones(len(zs))

        biz_rows: dict[str, int] = {}
        for b in inp.business_constraints:
            m, per_pair = x_filter(b, campaigns=True)
            cols, coef = measure(b, m, per_pair)
            rhs = float(b.valor)
            if b.unidad in ("pct_total", "pct_canal"):
                if b.unidad == "pct_total":
                    bm, bpp = np.ones(nx, bool), False
                else:
                    bm, bpp = x_filter(b, campaigns=False)
                bcols, bcoef = measure(b, bm, bpp)
                cols = np.r_[cols, bcols]
                coef = np.r_[coef, -rhs / 100.0 * bcoef]
                rhs = 0.0
            lo, hi = (-INF, rhs) if b.sentido == "<=" else (rhs, INF)
            biz_rows[b.id] = int(rows.add(np.zeros(len(cols), np.int64), cols, coef, lo, hi, 1)[0])

        # --- push to HiGHS
        ncol = nx + nz + n_aux
        if not ncol:  # nobody can be contacted: trivially optimal (unless a quota demands contacts)
            ok = all(b.sentido == "<=" or b.valor <= 0 for b in inp.business_constraints)
            return self._result(inp, xi, xp, xc, np.zeros(0, bool), cost_x, "optimo" if ok else "infactible",
                                None, log, t0)
        h = highspy.Highs()
        h.setOptionValue("output_flag", False)
        obj = np.r_[cost_x, np.zeros(nz + n_aux)]
        h.addCols(ncol, obj, np.zeros(ncol), np.ones(ncol), 0, np.zeros(0, np.int32), np.zeros(0, np.int32),
                  np.zeros(0))
        h.changeObjectiveSense(highspy.ObjSense.kMaximize)
        rows.push(h)
        t_build = time.perf_counter() - t0
        log.append(f"Restricciones: {rows.n:,} · construcción {t_build:.1f} s".replace(",", "."))

        # --- 1. LP relaxation: bound + shadow prices. Thanks to the x ≤ z rows it is almost integral.
        time_limit = _pf(prm, "optimizador.tiempo_max_s", 60.0)
        gap = _pf(prm, "optimizador.gap", 1e-3)
        t1 = time.perf_counter()
        # Interior point + crossover: measured 1.5x faster than simplex on 100k clients, still a vertex
        # (valid duals). The relaxation always runs to the end: without it there is no bound to certify.
        h.setOptionValue("solver", "ipm")
        h.run()
        h.setOptionValue("solver", "choose")
        duals, lp_val, bound = None, None, None
        lp_status = h.getModelStatus()
        if lp_status == highspy.HighsModelStatus.kInfeasible:
            log.append("El modelo es infactible: revise las restricciones de negocio (cuotas mínimas imposibles).")
            return self._result(inp, xi, xp, xc, np.zeros(nx, bool), cost_x, "infactible", None, log, t0)
        if lp_status == highspy.HighsModelStatus.kOptimal:
            sol = h.getSolution()
            rd = np.asarray(sol.row_dual)
            duals = {"capacity": {inp.channels[c]: float(rd[cap_rows[c]]) for c in range(C)},
                     "business": {k: float(rd[r]) for k, r in biz_rows.items()}}
            lp_val = np.asarray(sol.col_value)
            bound = h.getInfo().objective_function_value
            log.append(f"Relajación lineal: cota {bound:,.2f} en {time.perf_counter() - t1:.1f} s")

        int_cols = np.arange(nx + nz, dtype=np.int32)
        h.changeColsIntegrality(len(int_cols), int_cols, np.full(len(int_cols), highspy.HighsVarType.kInteger))
        h.setOptionValue("mip_rel_gap", gap)

        t_int = time.perf_counter()

        def remaining() -> float:  # optimizador.tiempo_max_s bounds the integer search
            return max(1.0, time_limit - (time.perf_counter() - t_int))

        # --- 2. LP-and-fix: keep every 0/1 the LP already decided, branch only on the fractional rest
        col, status_h, fixed_ok = None, None, False
        if lp_val is not None:
            v = lp_val[:nx + nz]
            frac = np.abs(v - np.round(v)) > 1e-6
            fix = np.nonzero(~frac)[0].astype(np.int32)
            h.changeColsBounds(len(fix), fix, np.round(v[fix]), np.round(v[fix]))
            h.setOptionValue("time_limit", remaining())
            t2 = time.perf_counter()
            h.run()
            info = h.getInfo()
            if info.primal_solution_status == 2:
                col = np.asarray(h.getSolution().col_value)
                obj_fix = float(obj @ col)
                rel = (bound - obj_fix) / max(abs(bound), 1e-9)
                fixed_ok = rel <= gap + 1e-12
                log.append(f"LP-and-fix: {int(frac.sum())} variables fraccionarias, objetivo {obj_fix:,.2f}, "
                           f"brecha vs. cota {rel:.4%} en {time.perf_counter() - t2:.1f} s")
            h.changeColsBounds(len(fix), fix, np.zeros(len(fix)), np.ones(len(fix)))  # unfix

        # --- 3. full branch and bound, warm-started, only if the fix was not good enough
        if fixed_ok:
            status = "optimo"
        else:
            if col is not None:
                ws = highspy.HighsSolution()
                ws.col_value = col.tolist()
                ws.value_valid = True
                h.setSolution(ws)
            h.setOptionValue("time_limit", remaining())
            t3 = time.perf_counter()
            h.run()
            status_h = h.getModelStatus()
            info = h.getInfo()
            log.append(f"HiGHS (B&B): {h.modelStatusToString(status_h)} en {time.perf_counter() - t3:.1f} s, "
                       f"brecha {info.mip_gap if np.isfinite(info.mip_gap) else 0:.4%}")
            if info.primal_solution_status == 2:
                col = np.asarray(h.getSolution().col_value)
            if status_h == highspy.HighsModelStatus.kOptimal:
                status = "optimo"
            elif status_h == highspy.HighsModelStatus.kInfeasible:
                status = "infactible"
                log.append("El modelo es infactible: revise las restricciones de negocio (cuotas mínimas imposibles).")
            elif col is not None:
                status = "factible"  # time limit with an incumbent
            else:
                status = "sin_solucion"
        has_sol = col is not None and status != "infactible"

        chosen = col[:nx] > 0.5 if has_sol else np.zeros(nx, bool)

        return self._result(inp, xi, xp, xc, chosen, cost_x, status, duals, log, t0)

    # ------------------------------------------------------------------ exact reduction
    def _solve_by_contacts(self, inp, prm, xi, xp, xc, x2z, zi, zc, cost_x, strict, log, t0) -> SolveResult:
        """Same model, solved on the contact variables Z_i^c only.

        When no constraint couples the products of different contacts (no business quotas, at most one
        channel per client), the best Z_i^{p,c} for an open contact are simply its M_c products with the
        highest positive objective coefficient (with strict hierarchy: its best top-ranked campaign
        first, contacts without one are not allowed). Substituting them leaves

            max Σ w_i^c Z_i^c   s.t.  Σ_c Z_i^c ≤ room_i,  Σ_i Z_i^c ≤ K_c,  0 ≤ Z ≤ 1

        a transportation problem whose constraint matrix is totally unimodular: the LP optimum is
        integral, so it is the MILP optimum, and its row duals are the exact shadow prices of K_c.
        """
        n, C = inp.n, len(inp.channels)
        nz, nx = len(zi), len(xi)
        slots = inp.max_products[zc].astype(np.int64)  # M_c per contact
        take = np.zeros(nx, bool)
        valid = np.ones(nz, bool)
        if strict:
            # Every contact must carry one of the client's best-ranked reachable campaigns (T_i): force
            # the most valuable of them, then fill the other M_c - 1 slots as usual.
            rank_x = inp.hierarchy_rank[xp]
            best = np.full(n, INF)
            np.minimum.at(best, xi, rank_x)
            top = rank_x == best[xi]
            o = np.lexsort((-cost_x, ~top, x2z))
            lead = o[np.r_[True, x2z[o][1:] != x2z[o][:-1]]] if nx else o
            valid = np.zeros(nz, bool)
            valid[x2z[lead[top[lead]]]] = True
            forced = lead[top[lead]]
            take[forced] = True
            slots = slots - valid
        rest = ~take
        order = np.lexsort((-cost_x, x2z))
        order = order[rest[order]]
        zs = x2z[order]
        first = np.searchsorted(zs, np.arange(nz))
        rank = np.arange(len(order)) - first[zs]
        take[order[(rank < slots[zs]) & (cost_x[order] > 0)]] = True
        take &= valid[x2z]
        w = np.bincount(x2z, weights=np.where(take, cost_x, 0.0), minlength=nz)
        zk = np.nonzero(valid & (w > 0))[0]
        m = len(zk)
        log.append(f"Reducción exacta a contactos: {m:,}".replace(",", ".") + " variables Z_i^c (sin cuotas ni "
                   "multicanal: cada contacto lleva sus M_c productos de mayor valor"
                   + (", empezando por su campaña de mayor jerarquía)" if strict else ")"))

        room = np.full(n, inp.channels_per_client, np.int64)
        if inp.weekly_room is not None:
            room = np.minimum(room, inp.weekly_room.astype(np.int64))
        z_on = np.zeros(nz, bool)
        duals, status = None, "optimo"
        if m:
            rows = _Rows()
            clients, crow = np.unique(zi[zk], return_inverse=True)
            rows.add(crow, np.arange(m), np.ones(m), -INF, room[clients].astype(float), len(clients))
            cap_rows = rows.add(zc[zk], np.arange(m), np.ones(m), -INF, inp.capacity.astype(float), C)
            h = highspy.Highs()
            h.setOptionValue("output_flag", False)
            h.setOptionValue("solver", "simplex")  # vertex solution -> integral by total unimodularity
            h.setOptionValue("presolve", "off")    # measured: 5x faster on 100k clients for this structure
            h.setOptionValue("time_limit", _pf(prm, "optimizador.tiempo_max_s", 60.0))
            h.addCols(m, w[zk], np.zeros(m), np.ones(m), 0, np.zeros(0, np.int32), np.zeros(0, np.int32),
                      np.zeros(0))
            h.changeObjectiveSense(highspy.ObjSense.kMaximize)
            rows.push(h)
            t1 = time.perf_counter()
            h.run()
            ok = h.getModelStatus() == highspy.HighsModelStatus.kOptimal
            sol = h.getSolution()
            val = np.asarray(sol.col_value)
            if ok:
                rd = np.asarray(sol.row_dual)
                duals = {"capacity": {inp.channels[c]: float(rd[cap_rows[c]]) for c in range(C)}, "business": {}}
            frac = np.abs(val - np.round(val)) > 1e-6
            log.append(f"HiGHS (LP): {h.modelStatusToString(h.getModelStatus())} en "
                       f"{time.perf_counter() - t1:.1f} s, {int(frac.sum())} valores fraccionarios")
            if frac.any() or not ok:  # numerical safety net: fall back to branch and bound
                h.changeColsIntegrality(m, np.arange(m, dtype=np.int32),
                                        np.full(m, highspy.HighsVarType.kInteger))
                h.setOptionValue("mip_rel_gap", _pf(prm, "optimizador.gap", 1e-3))
                h.run()
                val = np.asarray(h.getSolution().col_value)
                status = "optimo" if h.getModelStatus() == highspy.HighsModelStatus.kOptimal else "factible"
            z_on[zk] = val > 0.5
        chosen = take & z_on[x2z]
        return self._result(inp, xi, xp, xc, chosen, cost_x, status, duals, log, t0)

    # ------------------------------------------------------------------ helpers
    def _result(self, inp, xi, xp, xc, chosen, cost_x, status, duals, log, t0) -> SolveResult:
        n, C = inp.n, len(inp.channels)
        ci, cp, cc = xi[chosen], xp[chosen], xc[chosen]
        val = (inp.product_score[ci, cp] * inp.channel_score[ci, cc] * inp.business_value[cp])
        # campaign order inside a contact: hierarchy, then value; channel order: value of the contact
        pairs = pd.DataFrame({"client_idx": ci, "channel_idx": cc, "campaign_idx": cp,
                              "rank": inp.hierarchy_rank[cp] if len(cp) else np.zeros(0), "val": val})
        pairs = pairs.sort_values(["client_idx", "channel_idx", "rank", "val"], ascending=[True, True, True, False],
                                  kind="stable")
        pairs["orden"] = pairs.groupby(["client_idx", "channel_idx"]).cumcount() + 1
        contact_val = pairs.groupby(["client_idx", "channel_idx"])["val"].transform("sum")
        ch_rank = (pairs.assign(cv=contact_val).drop_duplicates(["client_idx", "channel_idx"])
                   .sort_values(["client_idx", "cv"], ascending=[True, False], kind="stable"))
        ch_rank["canal_orden"] = ch_rank.groupby("client_idx").cumcount() + 1
        pairs = pairs.merge(ch_rank[["client_idx", "channel_idx", "canal_orden"]], on=["client_idx", "channel_idx"])
        pairs = pairs[["client_idx", "channel_idx", "campaign_idx", "orden", "canal_orden"]].reset_index(drop=True)

        # status per client
        st = np.full(n, ST_NO_CAMPAIGN, dtype=object)
        usable_c = inp.channel_ok[:, None, :] & inp.allowed[None, :, :] & inp.eligible[:, :, None]
        has_elig = inp.eligible.any(axis=1)
        has_var = usable_c.any(axis=(1, 2))
        st[has_elig & ~has_var] = ST_NO_CHANNEL
        used = np.bincount(pairs.drop_duplicates(["client_idx", "channel_idx"])["channel_idx"].to_numpy(int),
                           minlength=C)
        full = used >= inp.capacity
        cand_ch = usable_c.any(axis=1)  # (n, C)
        all_full = ~np.any(cand_ch & ~full[None, :], axis=1)
        st[has_var & all_full] = ST_NO_CAPACITY
        st[has_var & ~all_full] = ST_NOT_SELECTED
        st[np.bincount(ci, minlength=n) > 0] = ST_ASSIGNED
        st[~inp.client_active] = ST_INACTIVE

        assignment = assemble_assignment(inp, pairs, st)
        pv = pair_values(inp, pairs) if len(pairs) else np.zeros(0)
        log.append(f"Valor esperado (métrica oficial): {pv.sum():,.2f} · objetivo del modelo: "
                   f"{float(cost_x[chosen].sum()):,.2f}")
        return SolveResult(
            assignment=assignment, objective=float(pv.sum()), status=status,
            solve_seconds=time.perf_counter() - t0, duals=duals,
            per_client_value=pd.Series(assignment["valor_esperado"].to_numpy(), index=inp.client_ids),
            unsupported=unsupported_features(self, inp), log=log, pairs=pairs, client_status=st,
            optimizer=self.name,
        )
