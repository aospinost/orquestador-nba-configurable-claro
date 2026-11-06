# Metodología — Orquestador NBA Configurable

> **Versión preliminar.** Este documento lo mantiene el responsable del modelo (Juan Reina). La consola lo muestra
> tal cual en la página *Metodología*. Las decisiones de modelado marcadas con **TODO** están pendientes.

## 1. El problema

Para cada cliente $i$ hay que decidir qué campañas $p$ ofrecerle y por qué canal $c$, maximizando el valor esperado
sin violar ninguna regla del negocio y respetando los cupos de cada canal. Los conjuntos, valores, umbrales, cupos y
reglas salen de la configuración: la tabla de símbolos de abajo se genera a partir de ella en cada corrida.

## 2. Variables

$$
Z_i^{p,c} \in \{0,1\}\quad\text{(ofrecer } p \text{ a } i \text{ por } c\text{)}, \qquad
Z_i^{c} \in \{0,1\}\quad\text{(contactar a } i \text{ por } c\text{)}
$$

## 3. Objetivo

$$
\max \sum_{i}\sum_{p}\sum_{c} \Big( w_{\text{valor}}\, SP_i^{p}\, SC_i^{c}\, VN_p \;+\; w_{\text{jer}}\, N_p \;+\; B_i^{p,c} \Big)\, Z_i^{p,c}
$$

- $SP_i^p \cdot SC_i^c \cdot VN_p$ es la métrica oficial de valor esperado.
- $N_p$ es el nivel de jerarquía de la campaña (1 la primera, 0 la última) y $w_{\text{jer}}$ su peso
  (`objetivo.peso_jerarquia`). **TODO:** cómo se pondera la jerarquía frente al valor.
- $B_i^{p,c}$ suma las reglas blandas activas (bonificar / penalizar). No cuenta en la métrica oficial.

## 4. Restricciones

| Restricción | Forma |
|---|---|
| Activación del canal y productos por contacto (R14) | $\sum_p Z_i^{p,c} \le M_c\, Z_i^{c}$ |
| Canales por cliente (R13) y tope semanal (R15) | $\sum_c Z_i^{c} \le \min(\text{canales\_por\_cliente},\ \text{tope} - \text{contactos ya recibidos})$ |
| Un contacto siempre lleva producto | $Z_i^{c} \le \sum_p Z_i^{p,c}$ y $Z_i^{p,c} \le Z_i^{c}$ (refuerza la relajación lineal) |
| Campaña una sola vez por cliente (solo si hay más de un canal por cliente) | $\sum_c Z_i^{p,c} \le 1$ |
| Cupo de cada canal (R16) | $\sum_i Z_i^{c} \le K_c$ |
| Jerarquía estricta (solo en `priorizacion.modo = jerarquia_estricta`) | $\sum_{c}\sum_{p \in T_i} Z_i^{p,c} \ge Z_i^{c'}\ \forall c'$, con $T_i$ las campañas alcanzables de mejor rango para $i$ |
| Elegibilidad (R01–R07), umbral de producto (R08) | $Z_i^{p,c} = 0$ si alguna regla excluye el par $(i,p)$ o $SP_i^p < U_p$ |
| Canal (R09–R11), canales permitidos (R12) | $Z_i^{p,c} = 0$ si el canal está bloqueado para $i$, $SC_i^c < U_c$ o $p$ no se permite por $c$ |
| Restricciones de negocio | $\sum_{(i,p,c) \in S} m_{i,p,c}\, Z_i^{p,c} \;\lessgtr\; L$ (cuotas lineales de `config_restricciones`) |

Las exclusiones no se escriben como millones de filas $Z \le 0$: esas variables simplemente no se crean (máscaras).
Es matemáticamente lo mismo y cada par eliminado conserva el ID de la regla que lo quitó, que es lo que muestra la
explicación de cada cliente.

## 5. Optimizadores

- **Línea base (codiciosa):** ordena a los clientes por el puntaje de su mejor campaña y asigna el mejor canal con
  cupo. Rápida y explicable; no ve el conjunto y agota primero los cupos escasos.
- **MILP (HiGHS, `engine/optimizers/milp.py`):** resuelve el modelo de la sección 4 con `highspy`.
  - Las reglas R02–R12 del borrador ($Z \le$ dummy) son las máscaras que produce el evaluador genérico de reglas,
    así que cualquier regla, constante derivada, canal o campaña que se agregue desde la consola entra al modelo sin
    tocar código.
  - **Reducción exacta.** Sin cuotas de negocio, sin jerarquía estricta y con un canal por cliente, los productos de
    un contacto solo dependen de ese contacto: son sus $M_c$ productos de mayor coeficiente positivo. Sustituyéndolos
    queda $\max \sum w_i^c Z_i^c$ s.a. $\sum_c Z_i^c \le 1$, $\sum_i Z_i^c \le K_c$, un problema de transporte
    con matriz totalmente unimodular: el óptimo lineal es entero y es el óptimo del MILP. Con la configuración
    inicial resuelve los 100.000 clientes en segundos.
  - Con la jerarquía estricta la reducción también es exacta: cada contacto empieza por su campaña de mayor rango.
  - Con cuotas de negocio o más de un canal por cliente se resuelve el modelo completo: primero la relajación lineal
    (cota y precios sombra), luego *LP-and-fix* (se fijan las variables que la relajación ya dejó en 0 o 1 y se
    ramifica solo sobre las fraccionarias) y, si la brecha frente a la cota supera `optimizador.gap`, el
    *branch and bound* completo arrancando de esa solución, todo dentro de `optimizador.tiempo_max_s`. Si el
    tiempo se agota se entrega la mejor solución encontrada (estado *factible*). Si las cuotas son imposibles el
    estado es *infactible* y nadie recibe acción.
  - **Precios sombra:** duales de la relajación lineal: cuánto valor esperado aporta una unidad
    más de cupo por canal o de límite en cada cuota.
  - **TODO (J. Reina):** ponderación de la jerarquía frente al valor (`objetivo.peso_jerarquia`, hoy 0) y la
    definición de jerarquía estricta de la tabla anterior.
