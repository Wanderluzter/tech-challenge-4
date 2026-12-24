"""Gera os JSONs da demonstração online (web/public/demo/) a partir da base real.

A demonstração publicada na Vercel não tem a API nem o índice (PyTorch, ChromaDB e o LLM não
cabem numa função serverless e precisariam de chave). Ela roda a interface React com
`VITE_DEMO=1` e lê estes arquivos estáticos:

- meta.json, base.json: calculados da base de documentos (data/processed/documents.parquet),
  com as mesmas funções da API (dashboard.base_metrics);
- qualidade.json: cópia de eval/resultado.json (a aba Qualidade da API lê o mesmo arquivo);
- respostas.json: as respostas de docs/EXEMPLOS.md, geradas pelo pipeline completo
  (`python -m voc_rag.cli examples`), no formato de /api/ask. UF, temas e dias de atraso de cada
  evidência vêm da base; o panorama do recorte é recalculado com os filtros da resposta.

Uso (depois de `make data` e `make prepare`):

    python scripts/export_demo.py

Só lê arquivos; não mexe na base, no índice nem nos logs.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from voc_rag.config import Settings  # noqa: E402
from voc_rag.dashboard import DELIVERY_LABELS, base_metrics  # noqa: E402
from voc_rag.query import to_mask  # noqa: E402
from voc_rag.themes import THEME_LABELS, THEME_QUESTIONS  # noqa: E402

OUT = ROOT / "web" / "public" / "demo"
EXAMPLES_MD = ROOT / "docs" / "EXEMPLOS.md"
EVAL_JSON = ROOT / "eval" / "resultado.json"


def stats(docs: pd.DataFrame, mask) -> dict:
    """Panorama do recorte, igual a Retriever._stats."""
    subset = docs[mask]
    total = int(len(subset))
    if total == 0:
        return {"total": 0}
    themes = subset["temas"].str.split("|").explode()
    counts = themes[themes != ""].value_counts()
    return {
        "total": total,
        "nota_media": round(float(subset["review_score"].mean()), 2),
        "por_nota": {int(k): int(v) for k, v in subset["review_score"].value_counts().sort_index().items()},
        "temas": [
            {"tema": name, "rotulo": THEME_LABELS[name], "n": int(n), "pct": round(100 * n / total, 1)}
            for name, n in counts.items()
        ],
    }


def field(block: str, name: str) -> str | None:
    match = re.search(rf"^\*\*{re.escape(name)}:\*\*\s*(.+)$", block, re.M)
    return match.group(1).strip() if match else None


EVIDENCE = re.compile(
    r"^- \*\*\[(\d+)\]\*\* `([0-9a-f]+)` · nota (\d) · ([\d-]+) · (\S+) · entrega (\S+) · sim ([\d.]+)(?: · (citada|não citada))?\s*\n\s+“(.*)”\s*$",
    re.M,
)
RETRIEVAL = re.compile(
    r"(\d+) candidatos densos \+ (\d+) lexicais → (\d+) únicos → (\d+) acima do limiar ([\d.]+) → (\d+) no contexto "
    r"\(similaridade máx\. ([\d.]+)\)"
)


def parse_examples(text: str) -> tuple[dict, list[dict]]:
    header, *sections = re.split(r"^## \d+\. ", text, flags=re.M)
    head = {
        "embeddings": re.search(r"Embeddings: `([^`]+)`", header).group(1),
        "provedor": re.search(r"Geração: `([^`]+)` / `([^`]+)`", header).group(1),
        "modelo": re.search(r"Geração: `([^`]+)` / `([^`]+)`", header).group(2),
        "limiar": float(re.search(r"Limiar de similaridade: ([\d.]+)", header).group(1)),
    }
    out = []
    for block in sections:
        block = block.split("\n---", 1)[0]
        question = block.splitlines()[0].strip()
        notes_raw = field(block, "Transformação da pergunta") or ""
        notes = [n.strip() for n in notes_raw.split(";") if n.strip()]
        search = re.search(r"→ “([^”]*)”", notes_raw)
        filters = json.loads(field(block, "Filtros aplicados").strip("`"))
        broad_line = field(block, "Pergunta ampla, expandida em sub-buscas pelos temas mais frequentes do recorte")
        queries = re.findall(r"“([^”]*)”", broad_line) if broad_line else []
        r = RETRIEVAL.search(field(block, "Recuperação")).groups()
        status_line = field(block, "Status")
        status = "ok" if status_line.startswith("ok") else "sem_evidencia"
        body = block.split(f"**Status:** {status_line}", 1)[1]
        if status == "ok":
            answer = body.split("**Evidências (avaliações recuperadas):**", 1)[0].strip()
            refusal_reason = None
        else:
            answer, _, motivo = body.partition("_Motivo:")
            answer = answer.strip()
            refusal_reason = motivo.strip().rstrip("_").strip()
        evidences = [
            {
                "ref": int(m[0]), "review_id": m[1], "review_score": int(m[2]), "data_compra": m[3],
                "categoria": m[4], "entrega_status": m[5], "similarity": float(m[6]), "citada": m[7] == "citada",
                "texto": m[8],
            }
            for m in EVIDENCE.findall(body.split("**Evidências (avaliações recuperadas):**", 1)[-1])
        ]
        out.append({
            "question": question, "notes": notes, "search_text": search.group(1) if search else question,
            "filters": filters, "queries": queries, "status": status, "answer": answer,
            "refusal_reason": refusal_reason, "evidences": evidences,
            "retrieval": {
                "n_dense": int(r[0]), "n_bm25": int(r[1]), "n_candidates": int(r[2]),
                "n_above_threshold": int(r[3]), "max_similarity": float(r[6]),
            },
        })
    return head, out


def main() -> int:
    settings = Settings()
    if not settings.documents_path.exists():
        print(f"Base não encontrada em {settings.documents_path}. Rode `make data` e `make prepare`.")
        return 1
    docs = pd.read_parquet(settings.documents_path)
    by_id = docs.set_index("review_id", drop=False)
    quality = json.loads(EVAL_JSON.read_text(encoding="utf-8"))
    support_by_question = {l["pergunta"]: l["sim_suporte"] for l in quality["recuperacao"]["linhas"]}
    head, examples = parse_examples(EXAMPLES_MD.read_text(encoding="utf-8"))
    base_stats = stats(docs, [True] * len(docs))

    answers = []
    for ex in examples:
        evidences = []
        for e in ex["evidences"]:
            row = by_id.loc[e["review_id"]]
            delay = row["dias_atraso"]
            evidences.append({
                "ref": e["ref"], "review_id": e["review_id"], "texto": str(row["texto"]),
                "review_score": int(row["review_score"]), "data_compra": str(row["data_compra"]),
                "categoria": str(row["categoria"]), "uf": str(row["uf"]),
                "entrega_status": str(row["entrega_status"]),
                "dias_atraso": None if pd.isna(delay) else int(delay),
                "temas": [t for t in str(row["temas"]).split("|") if t],
                "similarity": e["similarity"], "dense_rank": None, "bm25_rank": None,
            })
        slice_stats = stats(docs, to_mask(ex["filters"], docs))
        sims = sorted((e["similarity"] for e in evidences), reverse=True)
        support = support_by_question.get(ex["question"], sims[2] if len(sims) >= 3 else None)
        refused = ex["status"] != "ok"
        help_stats = slice_stats if slice_stats.get("total") else base_stats
        coverage = help_stats.get("temas", [])[:5] if refused else []
        answers.append({
            "question": ex["question"],
            "status": ex["status"],
            "answer": ex["answer"],
            "refusal_stage": "recuperacao" if refused else None,
            "refusal_reason": ex["refusal_reason"],
            "parsed": {"search_text": ex["search_text"], "notes": ex["notes"], "broad": bool(ex["queries"])},
            "filters": ex["filters"],
            "evidences": evidences,
            "cited_refs": sorted(e["ref"] for e in ex["evidences"] if e["citada"]),
            "retrieval": {
                "min_similarity": head["limiar"],
                "max_similarity": ex["retrieval"]["max_similarity"],
                "support_similarity": support,
                "confident_similarity": head["limiar"],
                "borderline": False,
                "n_dense": ex["retrieval"]["n_dense"],
                "n_bm25": ex["retrieval"]["n_bm25"],
                "n_candidates": ex["retrieval"]["n_candidates"],
                "n_above_threshold": ex["retrieval"]["n_above_threshold"],
                "queries": ex["queries"] or [ex["search_text"]],
                "stats": slice_stats,
            },
            "context": None,
            "warnings": [],
            "provider": head["provedor"] if not refused else "nenhum",
            "model": head["modelo"] if not refused else "nenhum",
            "requested_model": head["modelo"],
            "timings_ms": {},
            "coverage": coverage,
            "suggestions": [THEME_QUESTIONS[t["tema"]] for t in coverage if t["tema"] in THEME_QUESTIONS][:3],
        })

    meta = {
        "documentos": int(len(docs)),
        "embeddings": head["embeddings"],
        "provedor": head["provedor"],
        "modelo": head["modelo"],
        "modelos": [],
        "limiar": quality["ponta_a_ponta"]["limiar"],
        "limiar_confianca": quality["ponta_a_ponta"].get("limiar_confianca", quality["ponta_a_ponta"]["limiar"]),
        "top_k": settings.top_k,
        "categorias": sorted(docs["categoria"].unique().tolist()),
        "ufs": sorted(docs["uf"].dropna().unique().tolist()),
        "anos": sorted(int(a) for a in docs["ano"].dropna().unique()),
        "entrega": [{"valor": k, "rotulo": v} for k, v in DELIVERY_LABELS.items()],
        "exemplos": [a["question"] for a in answers],
    }

    OUT.mkdir(parents=True, exist_ok=True)
    files = {
        "meta.json": meta,
        "base.json": base_metrics(docs),
        "qualidade.json": quality,
        "respostas.json": answers,
    }
    for name, data in files.items():
        (OUT / name).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"{OUT / name}: {(OUT / name).stat().st_size:,} bytes")
    print(f"{len(answers)} respostas ({sum(a['status'] == 'ok' for a in answers)} respondidas)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
