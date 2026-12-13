"""Línea base de inferencia del encoder del RAG de RunCoach AI (issue #41).

Mide el encoder sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
en CPU, MPS (GPU de Apple) o TPU Trillium (TorchTPU), en modo eager, y evalúa
la calidad de recuperación (Recall@5 por documento) con el golden set del
Sprint 1.

Uso (desde la raíz del repositorio):

    python experiments/aceleracion/benchmark_encoder.py --device cpu --etiqueta cpu_mac
    python experiments/aceleracion/benchmark_encoder.py --device mps --etiqueta mps_mac
    python experiments/aceleracion/benchmark_encoder.py --device tpu --etiqueta tpu_v6e

Cada corrida escribe en experiments/aceleracion/resultados/<etiqueta>/:
config.json, entorno.json, log.txt, tiempos_crudos.csv, resumen.json,
calidad.json, tokens.json y, fuera de CPU, equivalencia.json.
"""

from __future__ import annotations

import argparse
import csv
import json
import platform
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path

import numpy as np

RAIZ = Path(__file__).resolve().parents[2]
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

import torch  # noqa: E402

MODELO = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
K = 5
# Solo los archivos que usan Transformers y sentence-transformers en PyTorch.
# El repositorio del modelo trae además versiones ONNX, OpenVINO y TensorFlow (unos 4 GB).
ARCHIVOS_MODELO = [
    "config.json", "model.safetensors", "modules.json", "sentence_bert_config.json",
    "config_sentence_transformers.json", "tokenizer.json", "tokenizer_config.json",
    "special_tokens_map.json", "sentencepiece.bpe.model", "unigram.json", "1_Pooling/*",
]


# --------------------------------------------------------------------------
# Registro
# --------------------------------------------------------------------------
class Log:
    """Imprime en pantalla y guarda una copia en log.txt."""

    def __init__(self) -> None:
        self.lineas: list[str] = []

    def __call__(self, *partes) -> None:
        texto = " ".join(str(p) for p in partes)
        print(texto, flush=True)
        self.lineas.append(texto)

    def guardar(self, ruta: Path) -> None:
        ruta.write_text("\n".join(self.lineas) + "\n", encoding="utf-8")


log = Log()
CARPETA_SALIDA: Path | None = None


def abortar(mensaje: str) -> None:
    """Enclavamiento: detiene la corrida con un mensaje explícito y guarda el log como evidencia."""
    log(f"[{ahora_utc()}] ABORTADO:", mensaje)
    if CARPETA_SALIDA is not None:
        CARPETA_SALIDA.mkdir(parents=True, exist_ok=True)
        log.guardar(CARPETA_SALIDA / "log.txt")
    raise SystemExit(f"ABORTADO: {mensaje}")


def ahora_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Entorno y trazabilidad
# --------------------------------------------------------------------------
def version(paquete: str) -> str | None:
    try:
        return metadata.version(paquete)
    except metadata.PackageNotFoundError:
        return None


def git(*args: str) -> str | None:
    try:
        salida = subprocess.run(["git", *args], cwd=RAIZ, capture_output=True, text=True, check=True)
        return salida.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def metadato_gce(ruta: str) -> str | None:
    """Lee el servidor de metadatos de Compute Engine. Fuera de una VM devuelve None."""
    url = f"http://metadata.google.internal/computeMetadata/v1/instance/{ruta}"
    try:
        peticion = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(peticion, timeout=1) as respuesta:
            return respuesta.read().decode().rsplit("/", 1)[-1]
    except Exception:  # noqa: BLE001 - fuera de GCE cualquier fallo significa "no disponible"
        return None


def entorno() -> dict:
    # Los resultados de corridas anteriores no cuentan como cambios en el código.
    porcelana = git("status", "--porcelain", "--", ".", ":(exclude)experiments/aceleracion/resultados")
    return {
        "fecha_utc": ahora_utc(),
        "commit_sha": git("rev-parse", "HEAD"),
        "arbol_limpio": porcelana == "" if porcelana is not None else None,
        "python": platform.python_version(),
        "sistema": platform.platform(),
        "arquitectura": platform.machine(),
        "procesador": platform.processor() or None,
        "gce_tipo_maquina": metadato_gce("machine-type"),
        "gce_zona": metadato_gce("zone"),
        "versiones": {
            p: version(p)
            for p in ["torch", "torch_tpu", "libtpu", "transformers", "tokenizers",
                      "sentence-transformers", "huggingface-hub", "numpy",
                      "langchain-text-splitters", "pyyaml"]
        },
    }


# --------------------------------------------------------------------------
# Dispositivo, sincronización y enclavamiento
# --------------------------------------------------------------------------
def preparar_dispositivo(nombre: str) -> torch.device:
    if nombre == "cpu":
        return torch.device("cpu")
    if nombre == "mps":
        if not torch.backends.mps.is_available():
            abortar("se pidió --device mps pero MPS no está disponible")
        return torch.device("mps")
    if nombre == "tpu":
        try:
            import torch_tpu  # noqa: F401 - registra el backend "tpu" en PyTorch
        except ImportError as error:
            abortar(f"no se pudo importar torch_tpu: {error}")
        return torch.device("tpu:0")
    abortar(f"dispositivo desconocido: {nombre}")
    raise AssertionError  # inalcanzable


def sincronizar(dispositivo: torch.device) -> None:
    """Espera a que el dispositivo termine. En CPU no hace falta."""
    if dispositivo.type != "cpu":
        torch.accelerator.synchronize()


def verificar(tensor: torch.Tensor, dispositivo: torch.device, que: str) -> str:
    """Enclavamiento: el tensor debe estar en el tipo de dispositivo pedido."""
    if tensor.device.type != dispositivo.type:
        abortar(f"{que} está en {tensor.device}, no en {dispositivo}")
    return str(tensor.device)


def prueba_de_humo(dispositivo: torch.device) -> dict:
    """Operación tensorial breve antes de cargar el encoder."""
    a = torch.arange(16, dtype=torch.float32).reshape(4, 4)
    esperado = a @ a.T
    inicio = time.perf_counter()
    b = a.to(dispositivo)
    c = b @ b.T
    sincronizar(dispositivo)
    ms = (time.perf_counter() - inicio) * 1000
    dispositivo_c = verificar(c, dispositivo, "la prueba de humo")
    correcto = bool(torch.allclose(c.cpu(), esperado))
    if not correcto:
        abortar("la prueba de humo dio un resultado distinto al de CPU")
    return {"dispositivo": dispositivo_c, "resultado_correcto": correcto, "ms": round(ms, 3)}


# --------------------------------------------------------------------------
# Datos
# --------------------------------------------------------------------------
def cargar_datos() -> tuple[list[dict], list[dict]]:
    from src.knowledge.chunking.chunker import chunk_knowledge_base

    fragmentos = chunk_knowledge_base(RAIZ / "data" / "knowledge_base")
    golden = json.loads((RAIZ / "data" / "evaluation" / "golden_set.json").read_text(encoding="utf-8"))
    return fragmentos, golden["casos"]


# --------------------------------------------------------------------------
# Encoder
# --------------------------------------------------------------------------
def mean_pooling(estados: torch.Tensor, mascara: torch.Tensor) -> torch.Tensor:
    """Pooling del modelo: promedio de los tokens ponderado por la máscara.

    Igual al módulo Pooling (mean) del modelo publicado. El modelo no incluye
    un módulo de normalización, así que la salida no se normaliza aquí.
    """
    m = mascara.unsqueeze(-1).to(estados.dtype)
    return (estados * m).sum(dim=1) / m.sum(dim=1).clamp(min=1e-9)


class Encoder:
    def __init__(self, ruta: str, dispositivo: torch.device, max_len: int) -> None:
        from transformers import AutoModel, AutoTokenizer

        self.dispositivo = dispositivo
        self.max_len = max_len
        self.tokenizer = AutoTokenizer.from_pretrained(ruta)
        modelo = AutoModel.from_pretrained(ruta)
        self.modelo = modelo.float().eval().to(dispositivo)

    def tokenizar(self, textos: list[str]) -> dict:
        return self.tokenizer(textos, padding="max_length", truncation=True,
                              max_length=self.max_len, return_tensors="pt")

    def a_dispositivo(self, lote: dict) -> dict:
        return {k: v.to(self.dispositivo) for k, v in lote.items()}

    @torch.no_grad()
    def codificar(self, lote_disp: dict) -> torch.Tensor:
        salida = self.modelo(**lote_disp)
        return mean_pooling(salida.last_hidden_state, lote_disp["attention_mask"])

    @torch.no_grad()
    def vectores(self, textos: list[str], lote: int = 8) -> np.ndarray:
        partes = []
        for i in range(0, len(textos), lote):
            v = self.codificar(self.a_dispositivo(self.tokenizar(textos[i:i + lote])))
            partes.append(v.cpu())
        return torch.cat(partes).numpy()


# --------------------------------------------------------------------------
# Medición
# --------------------------------------------------------------------------
def cronometrar(funcion, dispositivo: torch.device) -> tuple[float, object]:
    sincronizar(dispositivo)
    inicio = time.perf_counter()
    resultado = funcion()
    sincronizar(dispositivo)
    return (time.perf_counter() - inicio) * 1000, resultado


def estadisticas(muestras: list[float], lote: int) -> dict:
    x = np.array(muestras)
    p50 = float(np.percentile(x, 50))
    return {
        "n_mediciones": len(muestras),
        "unidad": "ms por lote",
        "p50_ms": round(p50, 4),
        "p95_ms": round(float(np.percentile(x, 95)), 4),
        "media_ms": round(float(x.mean()), 4),
        "min_ms": round(float(x.min()), 4),
        "max_ms": round(float(x.max()), 4),
        "cv_pct": round(float(100 * x.std() / x.mean()), 2),
        "throughput_textos_s_p50": round(lote * 1000 / p50, 2),
        "throughput_textos_s_media": round(lote * 1000 / float(x.mean()), 2),
    }


def lotes_de_consultas(consultas: list[str], lote: int, cantidad: int) -> list[list[str]]:
    """Recorre las 18 consultas en orden, de forma cíclica."""
    return [[consultas[(i * lote + j) % len(consultas)] for j in range(lote)] for i in range(cantidad)]


def medir_lote(enc: Encoder, consultas: list[str], lote: int, calentamiento: int,
               repeticiones: int, crudos: list[dict]) -> dict:
    dispositivo = enc.dispositivo
    lotes = lotes_de_consultas(consultas, lote, calentamiento + repeticiones)
    resultados = {}
    for modo in ("solo_encoder", "extremo_a_extremo"):
        muestras = []
        for i, textos in enumerate(lotes):
            if modo == "solo_encoder":
                # Entradas ya tokenizadas y en el dispositivo: mide forward + pooling.
                entradas = enc.a_dispositivo(enc.tokenizar(textos))
                ms, _ = cronometrar(lambda: enc.codificar(entradas), dispositivo)
            else:
                # Tokenizar + copiar al dispositivo + forward + pooling + copia a CPU.
                ms, _ = cronometrar(
                    lambda: enc.codificar(enc.a_dispositivo(enc.tokenizar(textos))).cpu(), dispositivo)
            fase = "calentamiento" if i < calentamiento else "medido"
            crudos.append({"modo": modo, "lote": lote, "fase": fase, "indice": i, "ms": round(ms, 4)})
            if fase == "medido":
                muestras.append(ms)
        resultados[modo] = estadisticas(muestras, lote)
        log(f"  lote {lote} {modo:18s} p50 {resultados[modo]['p50_ms']:.3f} ms  "
            f"p95 {resultados[modo]['p95_ms']:.3f} ms  "
            f"{resultados[modo]['throughput_textos_s_p50']:.1f} textos/s")
    return resultados


def memoria(dispositivo: torch.device) -> dict:
    import resource

    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS informa bytes; Linux, kilobytes.
    rss_mb = rss / 1e6 if sys.platform == "darwin" else rss / 1e3
    datos = {"rss_max_proceso_mb": round(rss_mb, 1)}
    if dispositivo.type == "mps":
        datos["mps_memoria_asignada_mb"] = round(torch.mps.current_allocated_memory() / 1e6, 1)
    return datos


# --------------------------------------------------------------------------
# Calidad
# --------------------------------------------------------------------------
def similitud(consultas: np.ndarray, corpus: np.ndarray) -> np.ndarray:
    """Similitud coseno exacta: la normalización se aplica solo para buscar."""
    q = consultas / np.linalg.norm(consultas, axis=1, keepdims=True)
    c = corpus / np.linalg.norm(corpus, axis=1, keepdims=True)
    return q @ c.T


def evaluar_calidad(casos: list[dict], fragmentos: list[dict], v_consultas: np.ndarray,
                    v_corpus: np.ndarray) -> dict:
    from src.evaluation.metrics import agregar, evaluar_caso

    sims = similitud(v_consultas, v_corpus)
    detalle, con_esperados, sin_esperados, fallos = [], [], [], []
    for i, caso in enumerate(casos):
        orden = np.argsort(-sims[i])[:K]
        top = [{
            "posicion": r + 1,
            "doc_id": fragmentos[j]["metadata"]["doc_id"],
            "chunk_index": fragmentos[j]["metadata"]["chunk_index"],
            "seccion": fragmentos[j]["metadata"].get("seccion"),
            "similitud": round(float(sims[i, j]), 4),
        } for r, j in enumerate(orden)]
        docs = [t["doc_id"] for t in top]
        fila = {"id": caso["id"], "consulta": caso["consulta"], "categoria": caso.get("categoria"),
                "docs_esperados": caso.get("docs_esperados", []), "top5": top}
        if caso.get("docs_esperados"):
            fila["metricas"] = evaluar_caso(docs, caso["docs_esperados"], K)
            con_esperados.append(fila)
            if fila["metricas"]["recall_at_k"] < 1.0:
                fallos.append({"id": caso["id"], "esperado": caso["docs_esperados"], "obtenido": docs,
                               "recall_at_5": fila["metricas"]["recall_at_k"]})
        else:
            sin_esperados.append(fila)
        detalle.append(fila)

    por_categoria = {}
    for cat in sorted({f["categoria"] for f in con_esperados}):
        por_categoria[cat] = agregar([f["metricas"] for f in con_esperados if f["categoria"] == cat])

    return {
        "k": K,
        "criterio": "Recall@5 por documento (doc_id), con metrics.py del Sprint 1",
        "denominador": f"{len(con_esperados)} consultas con docs_esperados",
        "global": agregar([f["metricas"] for f in con_esperados]),
        "por_categoria": por_categoria,
        "consultas_sin_documento_esperado": {
            "cantidad": len(sin_esperados),
            "nota": "El golden set no contiene consultas sin documento esperado." if not sin_esperados else "",
            "casos": sin_esperados,
        },
        "fallos_observados": fallos,
        "detalle": detalle,
    }


def longitudes_de_tokens(enc: Encoder, textos: list[str]) -> dict:
    largos = [len(ids) for ids in enc.tokenizer(textos, truncation=False)["input_ids"]]
    x = np.array(largos)
    excedidos = x > enc.max_len
    perdidos = np.clip(x - enc.max_len, 0, None)
    return {
        "n_textos": len(largos),
        "max_length": enc.max_len,
        "tokens_media": round(float(x.mean()), 1),
        "tokens_mediana": float(np.median(x)),
        "tokens_min": int(x.min()),
        "tokens_max": int(x.max()),
        "textos_truncados": int(excedidos.sum()),
        "pct_textos_truncados": round(100 * float(excedidos.mean()), 1),
        "pct_tokens_perdidos": round(100 * float(perdidos.sum() / x.sum()), 1),
        "largos": largos,
    }


def equivalencia(v_disp: np.ndarray, v_cpu: np.ndarray, top_disp: list, top_cpu: list) -> dict:
    a = v_disp / np.linalg.norm(v_disp, axis=1, keepdims=True)
    b = v_cpu / np.linalg.norm(v_cpu, axis=1, keepdims=True)
    cos = (a * b).sum(axis=1)
    iguales = sum(1 for x, y in zip(top_disp, top_cpu) if x == y)
    return {
        "coseno_min": round(float(cos.min()), 6),
        "coseno_media": round(float(cos.mean()), 6),
        "dif_abs_max": float(np.abs(v_disp - v_cpu).max()),
        "consultas_con_top5_identico": f"{iguales}/{len(top_cpu)}",
    }


# --------------------------------------------------------------------------
# Programa principal
# --------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--device", choices=["cpu", "mps", "tpu"], required=True)
    p.add_argument("--etiqueta", help="Nombre de la carpeta de resultados (por defecto, el dispositivo)")
    p.add_argument("--lotes", default="1,8", help="Tamaños de lote separados por coma")
    p.add_argument("--calentamiento", type=int, default=5)
    p.add_argument("--repeticiones", type=int, default=30)
    p.add_argument("--max-length", type=int, default=128)
    p.add_argument("--revision", default=REVISION)
    p.add_argument("--modelo", default=MODELO, help="Repositorio de Hugging Face o ruta local")
    p.add_argument("--sin-equivalencia", action="store_true", help="No comparar contra CPU")
    p.add_argument("--sin-referencia", action="store_true",
                   help="No verificar el pooling contra sentence-transformers")
    p.add_argument("--exigir-arbol-limpio", action="store_true",
                   help="Abortar si hay cambios sin commit (para la corrida oficial)")
    args = p.parse_args()

    global CARPETA_SALIDA
    etiqueta = args.etiqueta or args.device
    salida = RAIZ / "experiments" / "aceleracion" / "resultados" / etiqueta
    CARPETA_SALIDA = salida
    lotes = [int(x) for x in args.lotes.split(",")]
    torch.manual_seed(0)

    # 1. Trazabilidad (antes de escribir nada, para que el árbol esté limpio)
    info = entorno()
    if args.exigir_arbol_limpio and not info["arbol_limpio"]:
        abortar("hay cambios sin commit; el SHA no representaría el código ejecutado")
    salida.mkdir(parents=True, exist_ok=True)
    config = {
        "modelo": args.modelo, "revision_pesos_y_tokenizer": args.revision,
        "dispositivo_pedido": args.device, "etiqueta": etiqueta, "modo": "eager",
        "precision": "float32", "max_length": args.max_length, "padding": "max_length",
        "truncation": True, "pooling": "mean (mascara de atencion)",
        "normalizacion_en_encoder": False, "normalizacion_en_busqueda": "L2 (similitud coseno)",
        "busqueda": "exacta, similitud coseno contra todo el corpus", "k": K,
        "archivos_del_modelo_descargados": ARCHIVOS_MODELO,
        "lotes": lotes, "calentamiento": args.calentamiento, "repeticiones": args.repeticiones,
        "consultas_para_tiempos": "18 consultas del golden set, recorridas en orden ciclico",
        "solo_encoder_incluye": "forward + pooling; sin tokenizar, sin copia de entrada ni de salida",
        "extremo_a_extremo_incluye": "tokenizar + copia a dispositivo + forward + pooling + copia a CPU",
        "sincronizacion": "torch.accelerator.synchronize() antes de iniciar y antes de detener (no en CPU)",
    }
    log(f"[{ahora_utc()}] Inicio  dispositivo={args.device}  etiqueta={etiqueta}")
    log(f"Commit {info['commit_sha']}  arbol limpio: {info['arbol_limpio']}  Python {info['python']}")
    log(f"Tipo de maquina GCE: {info['gce_tipo_maquina']}  zona: {info['gce_zona']}")

    # 2. Dispositivo y prueba de humo
    dispositivo = preparar_dispositivo(args.device)
    humo = prueba_de_humo(dispositivo)
    log(f"Prueba de humo: {humo}")

    # 3. Datos
    fragmentos, casos = cargar_datos()
    textos_corpus = [f["texto"] for f in fragmentos]
    consultas = [c["consulta"] for c in casos]
    log(f"Corpus: {len(textos_corpus)} fragmentos  Golden set: {len(casos)} consultas")

    # 4. Descarga y carga del modelo, medidas por separado
    from huggingface_hub import snapshot_download

    if Path(args.modelo).exists():
        ruta, t_descarga = args.modelo, 0.0
    else:
        t0 = time.perf_counter()
        ruta = snapshot_download(args.modelo, revision=args.revision, allow_patterns=ARCHIVOS_MODELO)
        t_descarga = time.perf_counter() - t0
    t0 = time.perf_counter()
    enc = Encoder(ruta, dispositivo, args.max_length)
    sincronizar(dispositivo)
    t_carga = time.perf_counter() - t0
    log(f"Descarga del modelo: {t_descarga:.2f} s  Carga en {dispositivo}: {t_carga:.2f} s")

    # 5. Enclavamiento: pesos, entradas y salida
    entrada = enc.a_dispositivo(enc.tokenizar([consultas[0]]))
    dispositivos = {
        "pesos": verificar(next(enc.modelo.parameters()), dispositivo, "los pesos del modelo"),
        "entradas": verificar(entrada["input_ids"], dispositivo, "las entradas"),
    }

    # 6. Primera inferencia sincronizada
    ms_primera, vector = cronometrar(lambda: enc.codificar(entrada), dispositivo)
    dispositivos["salida_antes_de_copiar_a_cpu"] = verificar(vector, dispositivo, "la salida del encoder")
    log(f"Dispositivos: {dispositivos}")
    log(f"Primera inferencia (lote 1, sincronizada): {ms_primera:.2f} ms")

    # 7. Estado estable por tamaño de lote
    crudos: list[dict] = []
    rendimiento = {}
    for lote in lotes:
        log(f"Lote {lote}: {args.calentamiento} de calentamiento + {args.repeticiones} medidos")
        rendimiento[f"lote_{lote}"] = medir_lote(enc, consultas, lote, args.calentamiento,
                                                 args.repeticiones, crudos)

    # 8. Indexación del corpus (aparte) y vectores de consultas
    ms_indexacion, v_corpus = cronometrar(lambda: enc.vectores(textos_corpus, lote=8), dispositivo)
    v_consultas = enc.vectores(consultas, lote=8)
    log(f"Indexacion de {len(textos_corpus)} fragmentos (lote 8, incluye tokenizar y copiar): "
        f"{ms_indexacion:.1f} ms")

    # 9. Calidad
    calidad = evaluar_calidad(casos, fragmentos, v_consultas, v_corpus)
    g = calidad["global"]
    log(f"Calidad: Recall@5 {g['recall_at_k']}  MRR {g['mrr']}  hit rate {g['hit_rate']}  "
        f"({calidad['denominador']})")
    for f in calidad["fallos_observados"]:
        log(f"  Fallo {f['id']}: esperado {f['esperado']} obtenido {f['obtenido']}")

    # 10. Longitudes de tokens (truncamiento)
    tokens = {"corpus": longitudes_de_tokens(enc, textos_corpus),
              "consultas": longitudes_de_tokens(enc, consultas)}
    t = tokens["corpus"]
    log(f"Truncamiento del corpus: {t['textos_truncados']}/{t['n_textos']} fragmentos superan "
        f"{t['max_length']} tokens; se pierde el {t['pct_tokens_perdidos']} % de los tokens")

    # 11. Referencias en CPU: pooling contra sentence-transformers y equivalencia
    resumen_ref = {}
    if not args.sin_referencia or (dispositivo.type != "cpu" and not args.sin_equivalencia):
        enc_cpu = enc if dispositivo.type == "cpu" else Encoder(ruta, torch.device("cpu"), args.max_length)
        v_consultas_cpu = enc_cpu.vectores(consultas, lote=8)
        if not args.sin_referencia:
            from sentence_transformers import SentenceTransformer

            st = SentenceTransformer(ruta, device="cpu")
            v_st = st.encode(consultas, convert_to_numpy=True, normalize_embeddings=False)
            ref = equivalencia(v_consultas_cpu, v_st, [0], [0])
            ref.pop("consultas_con_top5_identico")
            resumen_ref["pooling_vs_sentence_transformers"] = ref
            log(f"Pooling frente a sentence-transformers (CPU): coseno min {ref['coseno_min']}  "
                f"dif abs max {ref['dif_abs_max']:.2e}")
        if dispositivo.type != "cpu" and not args.sin_equivalencia:
            v_corpus_cpu = enc_cpu.vectores(textos_corpus, lote=8)
            top_disp = [list(np.argsort(-fila)[:K]) for fila in similitud(v_consultas, v_corpus)]
            top_cpu = [list(np.argsort(-fila)[:K]) for fila in similitud(v_consultas_cpu, v_corpus_cpu)]
            eq = equivalencia(np.vstack([v_consultas, v_corpus]), np.vstack([v_consultas_cpu, v_corpus_cpu]),
                              top_disp, top_cpu)
            resumen_ref["equivalencia_vs_cpu"] = eq
            (salida / "equivalencia.json").write_text(json.dumps(eq, indent=2), encoding="utf-8")
            log(f"Equivalencia frente a CPU: {eq}")

    # 12. Guardar evidencia
    resumen = {
        "fecha_utc": ahora_utc(),
        "dispositivo": str(dispositivo),
        "prueba_de_humo": humo,
        "dispositivos_tensores": dispositivos,
        "descarga_modelo_s": round(t_descarga, 3),
        "carga_modelo_s": round(t_carga, 3),
        "primera_inferencia_ms": round(ms_primera, 3),
        "rendimiento": rendimiento,
        "indexacion_corpus_ms": round(ms_indexacion, 2),
        "memoria": memoria(dispositivo),
        "calidad_global": calidad["global"],
        "truncamiento_corpus": {k: v for k, v in tokens["corpus"].items() if k != "largos"},
        **resumen_ref,
    }
    (salida / "config.json").write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    (salida / "entorno.json").write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")
    (salida / "resumen.json").write_text(json.dumps(resumen, indent=2, ensure_ascii=False), encoding="utf-8")
    (salida / "calidad.json").write_text(json.dumps(calidad, indent=2, ensure_ascii=False), encoding="utf-8")
    (salida / "tokens.json").write_text(json.dumps(tokens, indent=2, ensure_ascii=False), encoding="utf-8")
    with (salida / "tiempos_crudos.csv").open("w", newline="", encoding="utf-8") as f:
        escritor = csv.DictWriter(f, fieldnames=["modo", "lote", "fase", "indice", "ms"])
        escritor.writeheader()
        escritor.writerows(crudos)
    log(f"[{ahora_utc()}] Fin. Resultados en {salida.relative_to(RAIZ)}")
    log.guardar(salida / "log.txt")


if __name__ == "__main__":
    main()
