"""MILP optimizer (J. Reina's model): exactness, zero violations, and robustness to config changes."""
import itertools

import numpy as np
import pandas as pd
import pytest

from engine import metrics, pipeline, preprocess
from engine.config_store import BusinessConstraint
from engine.optimizers import get_optimizer
from engine.optimizers.base import SolveInput

from tests.test_rules import add_rows, set_rule


def _tight(cfg, factor=0.05):
    """Scale capacities down so they bind on the 5.000-client sample."""
    t = cfg.tables["canales"]
    t["capacidad"] = [str(max(1, int(float(v) * factor))) for v in t["capacidad"]]
    return cfg


@pytest.fixture(scope="module")
def tight_runs(sample, initial_cfg):
    cfg = _tight(initial_cfg.copy())
    return {o: pipeline.run(cfg, sample, o) for o in ("greedy", "milp")}


def test_milp_available_and_registered():
    opt = get_optimizer("milp")
    assert opt.available
    assert {"restricciones_negocio", "precios_sombra", "jerarquia_estricta", "multicanal"} <= opt.supports


def test_milp_no_violations_and_beats_greedy(tight_runs):
    g, m = tight_runs["greedy"], tight_runs["milp"]
    assert m.result.status == "optimo"
    assert m.metrics["violaciones"] == 0
    assert m.metrics["valor_esperado"] >= g.metrics["valor_esperado"] - 1e-6
    for c, u in m.metrics["uso_capacidad"].items():
        assert u["usado"] <= u["cupo"], c
    assert not m.result.unsupported
    assert (m.parrilla["razon"].str.len() > 20).all()


def test_milp_duals(tight_runs):
    d = tight_runs["milp"].result.duals
    assert set(d["capacity"]) == set(tight_runs["milp"].inp.channels)
    assert all(v >= -1e-9 for v in d["capacity"].values())
    assert max(d["capacity"].values()) > 0  # some channel binds at 5 % capacity


def _brute_force(inp: SolveInput) -> float:
    """Exhaustive optimum of the model on a tiny instance (one channel per client)."""
    n, P, C = inp.n, len(inp.campaigns), len(inp.channels)
    options = []  # per client: list of (channel or None, value)
    for i in range(n):
        opts = [(None, 0.0)]
        if inp.client_active[i]:
            for c in range(C):
                ok = [p for p in range(P) if inp.eligible[i, p] and inp.channel_ok[i, c] and inp.allowed[p, c]]
                for k in range(1, int(inp.max_products[c]) + 1):
                    for sub in itertools.combinations(ok, k):
                        v = sum(inp.product_score[i, p] * inp.channel_score[i, c] * inp.business_value[p]
                                for p in sub)
                        opts.append((c, v))
        options.append(opts)
    best = 0.0
    for combo in itertools.product(*options):
        used = np.bincount([c for c, _ in combo if c is not None], minlength=C)
        if np.all(used <= inp.capacity):
            best = max(best, sum(v for _, v in combo))
    return best


def test_milp_matches_brute_force():
    rng = np.random.default_rng(7)
    n, P, C = 6, 3, 2
    inp = SolveInput(
        client_ids=np.array([f"T{i}" for i in range(n)]), campaigns=["A", "B", "Cc"], channels=["x", "y"],
        product_score=rng.uniform(0.3, 1, (n, P)), channel_score=rng.uniform(0.2, 1, (n, C)),
        business_value=np.array([1.0, 0.8, 0.4]), hierarchy_rank=np.array([1.0, 2.0, 3.0]),
        eligible=rng.uniform(size=(n, P)) > 0.25, channel_ok=rng.uniform(size=(n, C)) > 0.2,
        allowed=np.array([[True, True], [True, True], [False, True]]), soft_bonus=np.zeros((n, P, C)),
        capacity=np.array([1, 3]), max_products=np.array([1, 2]), channels_per_client=1,
        client_active=np.array([True] * (n - 1) + [False]), business_constraints=[], exclusion_reasons={},
        params={"objetivo.peso_valor": "1", "objetivo.peso_jerarquia": "0", "optimizador.gap": "0"},
    )
    res = get_optimizer("milp").solve(inp)
    assert res.status == "optimo"
    assert res.objective == pytest.approx(_brute_force(inp), abs=1e-9)


def test_new_rules_constants_and_channel_still_zero_violations(sample, cfg):
    """Rules, constants and a channel added from config only: the MILP honours them without code."""
    df = sample.copy()
    rng = np.random.default_rng(1)
    df["score_canal_app"] = rng.uniform(0, 1, len(df))
    df["usa_app"] = rng.integers(0, 2, len(df))
    add_rows(cfg, "canales", [{"id": "app", "nombre": "App Mi Claro", "columna_score": "score_canal_app",
                               "capacidad": "300", "max_productos": "3", "umbral_score": "0.5",
                               "columna_autorizacion": "usa_app", "orden_preferencia": "5", "activo": "1"}])
    t = cfg.tables["campanas"]
    t["canales_permitidos"] = t["canales_permitidos"] + "|app"
    add_rows(cfg, "constantes", [
        {"id": "MAYOR_i", "nombre": "Cliente mayor de 65 o estrato 1", "tipo": "binaria", "nivel": "cliente",
         "por_campana": "0", "orden": "1", "atributo": "edad", "operador": ">", "valor": "65", "conector": "",
         "activa": "1"},
        {"id": "MAYOR_i", "nombre": "Cliente mayor de 65 o estrato 1", "tipo": "binaria", "nivel": "cliente",
         "por_campana": "0", "orden": "2", "atributo": "estrato", "operador": "==", "valor": "1", "conector": "O",
         "activa": "1"}])
    add_rows(cfg, "reglas", [
        {"id": "R90", "nombre": "Sin terminales a clientes mayores", "tipo": "elegibilidad",
         "alcance_nivel": "campana", "alcance_valores": "C-TER", "atributo": "MAYOR_i", "operador": "==",
         "valor": "1", "accion": "excluir", "peso": "", "activa": "1"},
        {"id": "R91", "nombre": "Sin SMS a quien ya recibió 3 SMS", "tipo": "canal", "alcance_nivel": "canal",
         "alcance_valores": "sms", "atributo": "contactos_sms_mes", "operador": ">=", "valor": "3",
         "accion": "excluir", "peso": "", "activa": "1"},
        {"id": "R92", "nombre": "Bono WhatsApp a digitales", "tipo": "canal", "alcance_nivel": "canal",
         "alcance_valores": "whatsapp", "atributo": "usa_redes_sociales", "operador": "==", "valor": "1",
         "accion": "bonificar", "peso": "0.05", "activa": "1"}])
    set_rule(cfg, "R03", valor="24")  # threshold moved from config
    _tight(cfg, 0.1)
    out = pipeline.run(cfg, df, "milp")
    assert out.result.status == "optimo"
    assert out.metrics["violaciones"] == 0
    a = out.parrilla.set_index("id_cliente")
    d = df.set_index("id_cliente")
    has_ter = (a[[c for c in a.columns if c.startswith("campana_")]] == "C-TER").any(axis=1)
    old = (d["edad"] > 65) | (d["estrato"] == 1)
    assert not (has_ter & old.loc[a.index]).any()
    assert (d.loc[a.index[has_ter], "edad_equipo_meses"] >= 24).all()
    assert not ((a["canal"] == "sms") & (d.loc[a.index, "contactos_sms_mes"] >= 3)).any()
    assert out.metrics["uso_capacidad"]["app"]["usado"] <= 300
    assert "campana_3" in out.result.assignment.columns
    assert out.metrics["bono_reglas_blandas"] > 0


def test_business_constraints_are_enforced(sample, cfg):
    _tight(cfg, 0.1)
    run0 = pipeline.run(cfg, sample, "milp")
    free, inp = run0.metrics, run0.inp
    p = inp.campaigns.index("C-TER")
    reachable = int((inp.client_active & inp.eligible[:, p]
                     & (inp.channel_ok & inp.allowed[p][None, :]).any(axis=1)).sum())
    assert free["productos_por_campana"]["C-TER"] < reachable
    n_ter = reachable - 50  # quota = every client who can receive a terminal offer (binding)
    add_rows(cfg, "restricciones", [
        {"id": "Q1", "nombre": "Mínimo de terminales", "campanas": "C-TER", "canales": "*", "segmento": "",
         "metrica": "productos", "sentido": ">=", "valor": str(n_ter + 50), "unidad": "absoluto", "activa": "1"},
        {"id": "Q2", "nombre": "OTT máximo 20 % de los contactos de WhatsApp", "campanas": "C-OTT",
         "canales": "whatsapp", "segmento": "", "metrica": "contactos", "sentido": "<=", "valor": "20",
         "unidad": "pct_canal", "activa": "1"},
        {"id": "Q3", "nombre": "Valor de SMS máximo 30 % del total", "campanas": "*", "canales": "sms",
         "segmento": "", "metrica": "valor", "sentido": "<=", "valor": "30", "unidad": "pct_total",
         "activa": "1"}])
    out = pipeline.run(cfg, sample, "milp")
    assert out.result.status == "optimo"
    assert out.metrics["violaciones"] == 0
    status = {b["id"]: b for b in out.metrics["restricciones_negocio"]}
    assert all(b["cumple"] for b in status.values()), status
    assert status["Q1"]["valor_actual"] >= n_ter + 50
    assert set(out.result.duals["business"]) == {"Q1", "Q2", "Q3"}
    assert out.metrics["valor_esperado"] <= free["valor_esperado"] + 1e-6


def test_contact_quota_with_segment(sample, cfg):
    add_rows(cfg, "constantes", [
        {"id": "JOVEN_i", "nombre": "Cliente joven", "tipo": "binaria", "nivel": "cliente", "por_campana": "0",
         "orden": "1", "atributo": "edad", "operador": "<", "valor": "30", "conector": "", "activa": "1"}])
    add_rows(cfg, "restricciones", [
        {"id": "Q4", "nombre": "Máximo 100 contactos a jóvenes por correo", "campanas": "*", "canales": "correo",
         "segmento": "JOVEN_i", "metrica": "contactos", "sentido": "<=", "valor": "100", "unidad": "absoluto",
         "activa": "1"}])
    out = pipeline.run(cfg, sample, "milp")
    b = out.metrics["restricciones_negocio"][0]
    assert b["cumple"] and b["valor_actual"] <= 100
    assert out.metrics["violaciones"] == 0


def test_infeasible_quota_does_not_crash(sample, cfg):
    add_rows(cfg, "restricciones", [
        {"id": "Q9", "nombre": "Imposible", "campanas": "*", "canales": "asesor", "segmento": "",
         "metrica": "contactos", "sentido": ">=", "valor": "1000000", "unidad": "absoluto", "activa": "1"}])
    out = pipeline.run(cfg, sample, "milp")
    assert out.result.status == "infactible"
    assert out.metrics["violaciones"] == 0
    assert (out.parrilla["estado"] == "sin_accion").all()


def test_strict_hierarchy_and_multichannel(sample, cfg):
    cfg.set_param("priorizacion.modo", "jerarquia_estricta")
    cfg.set_param("politica_contacto.canales_por_cliente", "2")
    _tight(cfg, 0.1)
    out = pipeline.run(cfg, sample, "milp")
    assert out.result.status == "optimo"
    assert out.metrics["violaciones"] == 0
    inp, pairs = out.inp, out.result.pairs
    reach = inp.eligible[:, :, None] & inp.channel_ok[:, None, :] & inp.allowed[None, :, :]
    rank = np.where(reach.any(axis=2), inp.hierarchy_rank[None, :], np.inf).min(axis=1)
    got = pairs.groupby("client_idx")["campaign_idx"].agg(lambda s: inp.hierarchy_rank[s.to_numpy()].min())
    assert np.array_equal(got.to_numpy(), rank[got.index.to_numpy()])
    multi = out.parrilla[out.parrilla["canal"].str.contains("|", regex=False)]
    week = sample.set_index("id_cliente").loc[multi["id_cliente"], "contactos_semana_actual"]
    assert (week + 2 <= 3).all()


@pytest.mark.parametrize("modo", ["ponderado", "jerarquia_estricta"])
def test_exact_reduction_equals_full_model(sample, cfg, monkeypatch, modo):
    """The contact-level shortcut and the full MILP reach the same optimum."""
    from engine.optimizers.milp import MilpOptimizer
    cfg.set_param("priorizacion.modo", modo)
    _tight(cfg, 0.1)
    inp = preprocess.build_solve_input(sample.iloc[:2000].reset_index(drop=True), cfg)
    fast = MilpOptimizer().solve(inp)
    assert any("Reducción exacta" in line for line in fast.log)
    monkeypatch.setattr(MilpOptimizer, "use_reduction", False)
    inp.params = {**inp.params, "optimizador.gap": "0"}
    full = MilpOptimizer().solve(inp)
    assert not any("Reducción exacta" in line for line in full.log)
    assert fast.status == full.status == "optimo"
    assert fast.objective == pytest.approx(full.objective, rel=1e-9)
    assert fast.duals["capacity"] == pytest.approx(full.duals["capacity"], abs=1e-6)
