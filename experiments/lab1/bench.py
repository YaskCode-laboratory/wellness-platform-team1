from statistics import median
from time import perf_counter

import jax
import numpy as np

def multiply(matrix):
    return matrix @ matrix.T

def measure(operation, matrix):
    start = perf_counter()
    result = operation(matrix).block_until_ready()
    return (perf_counter() - start) * 1000, result

host_matrix = np.random.default_rng(0).random((512, 512), dtype=np.float32)
matrix = jax.device_put(host_matrix, jax.devices()[0]).block_until_ready()
print(jax.__version__, jax.default_backend(), jax.devices(), matrix.shape, matrix.dtype)
reference = host_matrix @ host_matrix.T

for label, operation in (("sin jit explícito", multiply), ("jit", jax.jit(multiply))):
    first_ms, result = measure(operation, matrix)
    for _ in range(3):
        measure(operation, matrix)
    samples = [measure(operation, matrix)[0] for _ in range(30)]
    np.testing.assert_allclose(np.asarray(result), reference, rtol=1e-4, atol=1e-4)
    print(label, "primera llamada ms:", first_ms, "mediana ms:", median(samples))
    print("muestras ms:", samples)
