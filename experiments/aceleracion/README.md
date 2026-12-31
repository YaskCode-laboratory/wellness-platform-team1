# Piloto de aceleración: línea base del encoder del RAG (issue #41)

Línea base reproducible de inferencia del encoder de embeddings del RAG de RunCoach AI en CPU, GPU (Apple M4, MPS) y TPU Trillium v6e, con evidencia de calidad de recuperación sobre el golden set del Sprint 1.

## 1. Estado de la entrega

| Componente | Estado |
| --- | --- |
| Laboratorio 1 (JAX, CPU del Apple M4) | Completado. `experiments/lab1/` |
| Script reproducible con selección de dispositivo | Completado. `benchmark_encoder.py` |
| Línea base en CPU (Apple M4) | Completada. `resultados/cpu_mac/` |
| Comparación en GPU (Apple M4, MPS) y prueba de equivalencia | Completada. `resultados/mps_mac/` |
| Corrida en TPU Trillium v6e (`tpu:0`) | **Pendiente.** Ver sección 9 |

La corrida en TPU es el único criterio de aceptación pendiente. Las secciones 9 y 10 documentan la ruta CPU, los pasos de validación pendientes y los comandos preparados para ejecutarla.

## 2. Carga seleccionada y justificación

**Componente:** el encoder de embeddings del RAG, que convierte consultas y fragmentos de la base de conocimiento en vectores para la recuperación semántica.

**Por qué esta carga.** En producción, el encoder es `text-embedding-004` de Vertex AI (ver `src/utils/config.py`): un servicio remoto que corre en la infraestructura de Google y que no puede ejecutarse en un acelerador propio. El issue sustituye ese servicio por un modelo abierto equivalente en función, `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`, que sí se ejecuta localmente y permite medir CPU, GPU y TPU con el mismo código.

**Peso de la carga en el sistema (ley de Amdahl).** El informe del Sprint 3 mide un tiempo promedio de 9 602 ms por solicitud (clasificación de intención 2 579 ms; agentes 6 820 ms), dominado por llamadas a Gemini. La codificación de una consulta con MiniLM en CPU tarda unos 10 ms (sección 7), es decir, del orden del 0,1 % del tiempo total. Acelerar el encoder no reduce de forma apreciable la latencia de RunCoach. El objetivo de este piloto es otro: establecer una línea base reproducible de una carga concreta y medible en distintos procesadores, como punto de partida para la optimización (Sprint 2) y el escalado (Sprint 3) de la materia.

## 3. Caracterización de la carga

| Aspecto | Valor |
| --- | --- |
| Entradas | 18 consultas de `data/evaluation/golden_set.json` y 80 fragmentos de `data/knowledge_base` generados por `src/knowledge/chunking/chunker.py` (611 caracteres en promedio, 165 a 879), en español |
| Modelo | Transformer BERT de 12 capas, multilingüe; salida de 384 dimensiones; ventana máxima de 128 tokens; módulos publicados: Transformer y Pooling (promedio), sin módulo de normalización |
| Operaciones | Tokenización (CPU); embeddings, atención y capas densas del transformer (dispositivo); mean pooling con máscara (dispositivo); similitud coseno exacta de 18 × 80 vectores (CPU) |
| Dimensiones | Lotes de 1 y 8 textos; tensores de entrada de lote × 128 tokens; matriz del corpus de 80 × 384 |
| Recursos registrados | Tiempo de descarga, carga, primera inferencia y estado estable; memoria máxima del proceso; memoria asignada en MPS |
| Dependencias remotas | Descarga única del modelo desde Hugging Face (revisión fija). En la aplicación real, Gemini y Vertex AI quedan fuera del alcance: no se ejecutan en el acelerador propio |

### Flujo de datos y cómputo

```mermaid
flowchart LR
    subgraph HOST["Host (CPU)"]
        KB["data/knowledge_base<br/>7 documentos"] --> CH["chunker.py<br/>80 fragmentos"]
        GS["golden_set.json<br/>18 consultas"] --> TK
        CH --> TK["Tokenizer<br/>padding fijo a 128"]
    end
    subgraph DEV["Dispositivo: cpu | mps | tpu:0"]
        ENC["Encoder MiniLM-L12<br/>modo eager, float32"] --> POOL["Mean pooling<br/>sin normalizar"]
    end
    subgraph HOST2["Host (CPU)"]
        SIM["Similitud coseno exacta<br/>top 5"] --> MET["metrics.py<br/>Recall@5, MRR"]
    end
    TK -- "copia host a dispositivo" --> ENC
    POOL -- "copia dispositivo a host" --> SIM
```

## 4. Selección de infraestructura

| Dispositivo | Compatibilidad | Disponibilidad | Perfil de la carga |
| --- | --- | --- | --- |
| CPU (Apple M4, ARM; host x86 de la VM) | Total: PyTorch y Transformers sin cambios | Inmediata y sin costo | Modelo pequeño y lotes de 1 a 8: la CPU es competitiva; es la línea base y la ruta de respaldo |
| GPU (Apple M4, backend `mps`) | Buena en PyTorch | Sin costo en el equipo local; no hay GPU de nube en el presupuesto | Paraleliza bien los lotes; es una GPU integrada de portátil, no de centro de datos |
| TPU Trillium v6e (`ct6e-standard-1t`) | Mediante TorchTPU, de publicación reciente: se valida con una prueba de humo | Sujeta a facturación, cuota, capacidad y un máximo de 4 horas | Diseñada para multiplicaciones de matrices grandes; con lote 1 y textos cortos, el despacho y las copias pueden dominar. Es la hipótesis a medir |

**Framework.** PyTorch con TorchTPU, como indica el issue. El modelo es nativo de PyTorch en Hugging Face, por lo que no requiere conversión. JAX se usa solo en el laboratorio 1. TensorFlow se descarta porque exigiría convertir el modelo.

**Estrategia de compilación.** La línea base se mide en modo eager, sin `torch.compile`. La compilación del grafo completo queda para el Sprint 2.

### Dónde se aplica XLA

- **Laboratorio 1 (JAX).** XLA compila todas las operaciones. Sin `jax.jit`, cada operación se compila por separado y se guarda en caché; con `jax.jit`, la función completa se compila como un solo programa. La diferencia aparece en la primera llamada y en el costo de despacho (sección 6).
- **Encoder en CPU y MPS (PyTorch).** No interviene XLA: PyTorch ejecuta sus propios kernels de CPU y de Metal.
- **Encoder en TPU (TorchTPU).** La ejecución en el chip pasa por el compilador XLA. En modo eager, las operaciones se compilan de forma incremental a medida que se ejecutan; con `torch.compile` se compilaría el grafo completo. El mecanismo exacto debe confirmarse con la documentación de TorchTPU y el log de la corrida. Por esta razón el script rellena todas las entradas a 128 tokens: con formas de tensor fijas se evita que cada lote de longitud distinta provoque una recompilación que contamine los tiempos.

## 5. Metodología

| Parámetro | Valor |
| --- | --- |
| Modelo y revisión (pesos y tokenizer) | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`, revisión `e8f8c211226b894fcb81acc59f3b34ba3efd5f42` |
| Carga | `transformers.AutoTokenizer` y `AutoModel` |
| Precisión | float32 |
| Longitud máxima, padding y truncamiento | 128 tokens; relleno fijo a 128; truncamiento activado |
| Pooling | Promedio de los tokens ponderado por la máscara de atención, igual al módulo Pooling del modelo |
| Normalización | No se aplica en el encoder (el modelo no la define); se aplica solo en la búsqueda, como parte de la similitud coseno |
| Verificación del pooling | Comparación en CPU contra `sentence-transformers` con los mismos archivos del modelo |
| Modo | Eager |
| Protocolo de tiempos | Descarga y carga del modelo medidas aparte; primera inferencia sincronizada (lote 1); por cada tamaño de lote, 5 lotes de calentamiento y 30 medidos; consultas del golden set en orden cíclico |
| Sincronización | `torch.accelerator.synchronize()` antes de iniciar y antes de detener el cronómetro (no aplica en CPU) |
| Modos medidos | **Solo encoder**: forward y pooling con entradas ya en el dispositivo, sin copia de salida. **Extremo a extremo**: tokenización, copia al dispositivo, forward, pooling y copia del resultado a CPU |
| Indexación | Codificación de los 80 fragmentos en lotes de 8, medida aparte |
| Búsqueda | Similitud coseno exacta contra los 80 vectores (sin índice aproximado) |
| Métrica de calidad | Recall@5 por documento (`doc_id`) con `src/evaluation/metrics.py`; se reportan los cinco resultados de cada consulta |
| Enclavamiento | El script verifica el dispositivo de los pesos, de las entradas y de la salida antes de copiarla a CPU, y aborta si no coinciden con el pedido. También aborta si el árbol de trabajo tiene cambios sin commit (`--exigir-arbol-limpio`) |

## 6. Laboratorio 1: JAX en CPU

Multiplicación de una matriz de 512 × 512 por su transpuesta (float32, semilla 0), con 3 llamadas de calentamiento y 30 medidas. Python 3.11.15, `jax` y `jaxlib` 0.10.2, Apple M4. La prueba de equivalencia contra NumPy pasa con `rtol` y `atol` de 1e-4.

| Modo | Primera llamada | p50 | p95 |
| --- | --- | --- | --- |
| Sin `jit` explícito | 236,4 ms | 0,290 ms | 0,317 ms |
| Con `jit` | 7,2 ms | 0,219 ms | 0,273 ms |

**Observaciones.**
- La primera llamada sin `jit` incluye el arranque del entorno de JAX, que ocurre una vez por proceso y recae sobre el primer modo medido. Las dos primeras llamadas no son comparables entre sí.
- En estado estable, `jit` es un 25 % más rápido. Con una sola operación no hay fusión posible; la diferencia corresponde al costo de despacho.
- Con 3 llamadas de calentamiento, el modo sin `jit` siguió acelerándose durante la medición. Por eso el encoder usa 5.
- Con Python 3.11, la versión más reciente de JAX disponible es la 0.10.2. Una corrida exploratoria con Python 3.14.4 y JAX 0.12.1 dio tiempos entre un 19 % y un 26 % menores, pero cambiaron a la vez la versión de Python, la de JAX y la temperatura del equipo, así que la diferencia no es atribuible a una sola causa.

## 7. Resultados del encoder

Commit ejecutado: `41c7aad39e1d0416cd6d23beeef7f69867e19965`, con el árbol limpio. Python 3.11.15, PyTorch 2.15.0, Transformers 5.27.1, Apple M4 (4 núcleos de rendimiento y 6 de eficiencia, 16 GB de memoria unificada).

### 7.1 Rendimiento

| Métrica | CPU (M4) | GPU (M4, MPS) | TPU v6e |
| --- | --- | --- | --- |
| Carga del modelo en el dispositivo | 2,22 s | 2,76 s | Pendiente |
| Primera inferencia (lote 1, sincronizada) | 246,5 ms | 749,4 ms | Pendiente |
| Lote 1, solo encoder: p50 / p95 | 10,08 / 10,79 ms | 6,99 / 7,16 ms | Pendiente |
| Lote 1, throughput (p50) | 99,2 textos/s | 143,1 textos/s | Pendiente |
| Lote 1, extremo a extremo: p50 | 9,92 ms | 7,47 ms | Pendiente |
| Lote 8, solo encoder: p50 / p95 | 49,11 / 62,34 ms | 27,99 / 28,22 ms | Pendiente |
| Lote 8, throughput (p50) | 162,9 textos/s | 285,8 textos/s | Pendiente |
| Lote 8, extremo a extremo: p50 | 50,82 ms | 28,96 ms | Pendiente |
| Indexación de los 80 fragmentos | 583,5 ms | 296,3 ms | Pendiente |

Unidades: milisegundos por lote; 30 mediciones por configuración tras 5 de calentamiento. Los tiempos crudos de cada lote, incluido el calentamiento, están en `resultados/<etiqueta>/tiempos_crudos.csv`.

### 7.2 Calidad de recuperación

| Métrica | CPU | MPS |
| --- | --- | --- |
| Recall@5 por documento | 0,9444 | 0,9444 |
| MRR | 0,838 | 0,838 |
| Hit rate | 0,9444 | 0,9444 |
| Denominador | 18 consultas con `docs_esperados` | 18 |
| Consultas sin documento esperado | 0 (el golden set no contiene ninguna) | 0 |

**Fallo observado.** EV-16 ("Qué pasa si como muy poco…", esperado KB-006) recupera KB-001, KB-001, KB-007, KB-001, KB-001. Es el mismo caso que falló en el Sprint 1 con `text-embedding-004`, por la distancia entre el lenguaje coloquial de la consulta y el vocabulario técnico del documento.

**Referencia del Sprint 1.** Con `text-embedding-004` se obtuvo Recall@3 = 0,944. La comparación es indicativa: cambian el encoder, la métrica (k = 3 frente a k = 5) y el tipo de búsqueda.

Los cinco resultados de cada consulta, con `doc_id`, índice del fragmento, sección y similitud, están en `resultados/<etiqueta>/calidad.json`.

### 7.3 Equivalencia y verificación del pooling

| Control | Resultado |
| --- | --- |
| Pooling propio frente a `sentence-transformers` (CPU) | Coseno mínimo 1,0; diferencia absoluta máxima 0 |
| Vectores MPS frente a CPU (18 consultas y 80 fragmentos) | Coseno mínimo 1,0; diferencia absoluta máxima 7,7 × 10⁻⁷ |
| Top 5 MPS frente a CPU | Idéntico en 18 de 18 consultas |

### 7.4 Truncamiento

50 de los 80 fragmentos superan los 128 tokens de la ventana del modelo, y se descarta el 21,0 % de los tokens del corpus. Aun así, el Recall@5 se mantiene en 0,944: el comienzo de cada fragmento, que incluye el prefijo `[título › sección]`, concentra la mayor parte de la información necesaria para recuperar el documento. Las longitudes por fragmento están en `resultados/<etiqueta>/tokens.json`.

## 8. Análisis

1. **El acelerador rinde más cuanto mayor es el lote.** La GPU del M4 supera a la CPU por 1,4 veces con lote 1, por 1,75 con lote 8 y por 2,0 en la indexación completa. Con poco trabajo por llamada, los costos fijos de lanzamiento y sincronización pesan más que el cálculo.
2. **El arranque en frío favorece a la CPU.** La primera inferencia en MPS (749 ms) triplica la de la CPU (246 ms), por la inicialización de Metal. En un servicio con consultas aisladas, ese costo inicial es relevante.
3. **Las copias empiezan a notarse fuera de la CPU.** En MPS, el modo extremo a extremo suma 0,5 ms al modo solo encoder con lote 1. En CPU no hay copia y ambos modos coinciden.
4. **La estabilidad difiere.** En el lote 8, el p95 de la GPU (28,2 ms) es casi igual a su p50, mientras que la CPU presentó una cola de 62 ms. En una primera corrida en CPU, el p95 del lote 8 fue de 49,6 ms; la mediana varió menos de un 2 % entre ambas corridas.
5. **El encoder no es el cuello de botella de RunCoach.** Con unos 10 ms por consulta en CPU, representa del orden del 0,1 % de una solicitud completa.

## 9. Limitaciones y ruta CPU

| Limitación | Efecto | Tratamiento |
| --- | --- | --- |
| Sin corrida en TPU a la fecha de esta versión | No se cumple aún el criterio de inferencia real en Trillium | Ruta CPU completa documentada; validaciones pendientes en la sección 10 |
| Ventana de 128 tokens | El 21 % de los tokens del corpus no se codifica | Medido y reportado; la calidad se mantiene |
| Equipo sin ventilador (MacBook Air) | Posible reducción térmica de frecuencia en cargas sostenidas | Corridas con el cargador conectado y reposo entre ellas; se reporta el p95 |
| GPU integrada de portátil | No representa una GPU de centro de datos | La comparación ilustra la diferencia de arquitectura, no de producto |
| CPU ARM local frente a host x86 de la VM | La comparación Mac frente a TPU mezcla máquina y acelerador | En la sesión TPU se mide también `--device cpu` en el host de la VM |
| Laboratorio 1: orden de medición | La primera llamada del primer modo incluye el arranque de JAX | Declarado; no se comparan las primeras llamadas |

## 10. Corrida en TPU: comandos y validaciones pendientes

### 10.1 Comprobaciones previas

- [ ] Cloud Billing: cuenta vinculada al proyecto, saldo, vigencia y cobertura de créditos para Compute Engine y TPU.
- [ ] API de Compute Engine habilitada (`compute.googleapis.com`).
- [ ] Roles IAM: Compute Instance Admin (v1), Service Account User y Service Usage Admin.
- [ ] Cuota de TPU v6e y de CPU en `us-east1` (alternativa `us-east5`).
- [ ] Alerta de presupuesto creada.

### 10.2 Estimación de costo previa

| Concepto | Estimación |
| --- | --- |
| Cómputo: 1 chip Trillium × 4 h × USD 2,70 por chip-hora (tarifa de referencia del issue) | USD 10,80 |
| Disco de arranque, IP externa efímera y transferencia durante 4 h | Del orden de centavos; a confirmar con la [calculadora de Google Cloud](https://cloud.google.com/products/calculator) para `us-east1` |
| **Total estimado antes de créditos** | **Unos USD 11** |

### 10.3 Comandos

Crear la VM (Compute Engine, a demanda):

```bash
gcloud compute instances create runcoach-tpu-41 \
    --zone=us-east1-d \
    --machine-type=ct6e-standard-1t \
    --image-project=ubuntu-os-accelerator-images \
    --image-family=ubuntu-accel-2204-amd64-tpu-v5e-v5p-v6e \
    --maintenance-policy=TERMINATE
```

Si falla la provisión, guardar el mensaje de error completo, revisar cuota y disponibilidad en `us-east5-a` y repetir allí.

Conectarse y preparar el entorno en la VM:

```bash
gcloud compute ssh runcoach-tpu-41 --zone=us-east1-d
git clone https://github.com/YaskCode-laboratory/wellness-platform-team1.git
cd wellness-platform-team1
git checkout experimentos/aceleracion
python3.11 -m venv .venv-exp
source .venv-exp/bin/activate
python -m pip install torch_tpu --extra-index-url https://download.pytorch.org/whl/cpu
python -m pip install -r experiments/aceleracion/requirements_cpu.txt
```

La instalación de TorchTPU debe ajustarse a la documentación vigente si la combinación con PyTorch y `libtpu` lo exige. Registrar `python -m pip freeze` en `resultados/tpu_v6e/`.

Ejecutar, en este orden:

```bash
python experiments/aceleracion/benchmark_encoder.py --device tpu --etiqueta tpu_v6e --exigir-arbol-limpio
python experiments/aceleracion/benchmark_encoder.py --device cpu --etiqueta cpu_host_v6e --exigir-arbol-limpio
```

El script registra automáticamente el tipo de máquina y la zona desde el servidor de metadatos de la VM. Para el laboratorio 1 en TPU, instalar JAX con soporte de TPU en un entorno aparte y ejecutar `experiments/lab1/bench.py` sin `JAX_PLATFORMS=cpu`.

Eliminar la VM y verificar que no queden recursos con cargo:

```bash
gcloud compute instances delete runcoach-tpu-41 --zone=us-east1-d
gcloud compute disks list
gcloud compute addresses list
```

### 10.4 Validaciones pendientes

1. Que la prueba de humo y el encoder se ejecuten en `tpu:0`, con los pesos, las entradas y la salida en la TPU.
2. Primera inferencia y estado estable en lote 1 y 8, con sincronización.
3. Equivalencia de los vectores frente a CPU y top 5 idéntico; si la TPU usa precisión reducida por defecto, documentar la diferencia.
4. Comparación justa con la CPU del host de la VM.
5. Resultado de acceso, zona efectiva, versiones (imagen, Python, PyTorch, TorchTPU, `libtpu`) y horas reales de uso.

### 10.5 Registro de uso y costo

| Concepto | Valor |
| --- | --- |
| Resultado de acceso | Pendiente |
| Zona y tipo efectivos | Pendiente |
| Horas reales de VM | Pendiente |
| Costo observado | Pendiente |
| Cobertura de créditos | Pendiente de verificación |

## 11. Reproducción

```bash
git clone https://github.com/YaskCode-laboratory/wellness-platform-team1.git
cd wellness-platform-team1
git checkout 41c7aad39e1d0416cd6d23beeef7f69867e19965
python3.11 -m venv .venv-exp
source .venv-exp/bin/activate
python -m pip install -r experiments/aceleracion/requirements_cpu.txt
python experiments/aceleracion/benchmark_encoder.py --device cpu --etiqueta cpu_repro
python experiments/aceleracion/benchmark_encoder.py --device mps --etiqueta mps_repro
```

El archivo `requirements_cpu.txt` se agregó en un commit posterior al ejecutado; las versiones que contiene son las del entorno de la corrida, también registradas en `resultados/<etiqueta>/entorno.json`. Con `git checkout 41c7aad` el archivo no existe todavía: en ese caso, instalar desde la rama `experimentos/aceleracion` o con las versiones de `entorno.json`. El modelo se descarga de Hugging Face en la primera corrida (solo los archivos de PyTorch, unos 470 MB).

**Cómo verificar el dispositivo.** El log de cada corrida imprime y guarda el dispositivo de la prueba de humo, de los pesos, de las entradas y de la salida del encoder antes de copiarla a CPU. Si alguno no coincide con el dispositivo pedido, la corrida se interrumpe con `ABORTADO`.

**Procedencia de las entradas.** Los 80 fragmentos que genera el chunker (documentos y chunker del commit `6b372af`, `langchain-text-splitters` 0.3.11) son idénticos a los del índice de producción: se verificó comparando sus identificadores, que incluyen un hash SHA-256 del texto. Los índices versionados en `5e75e21` y `6b372af` también contienen 80 fragmentos.

## 12. Estructura

```
experiments/
├── lab1/
│   ├── bench.py
│   ├── salida_cpu.txt
│   └── requirements_cpu.txt
└── aceleracion/
    ├── README.md
    ├── benchmark_encoder.py
    ├── requirements_cpu.txt
    └── resultados/
        ├── cpu_mac/   config.json  entorno.json  log.txt  resumen.json
        │              calidad.json  tokens.json  tiempos_crudos.csv
        └── mps_mac/   (lo mismo, más equivalencia.json)
```

No se publican credenciales, datos de la cuenta de Google Cloud ni registros privados. Las consultas son las del golden set del proyecto y los fragmentos provienen de la base de conocimiento propia.
