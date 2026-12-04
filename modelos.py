"""El modelo de MaaS de la plataforma, en un solo lugar.

Lo usan el chat (el modelo que pasa la pregunta a PPL y el del asistente, ver
`capabilities.maas_llm_model`), text to visualization, el análisis de los campos
del Builder (`semantica`) y las reglas de Security Analytics que se derivan del
dataset (`seguridad_derivada`). La generación del filtro de Logstash va aparte,
con glm (`maas_integrator`).

MaaS retira modelos con fecha: `deepseek-v4-flash` el 2026-10-08 y
`deepseek-v4.1-flash` a fines de 2026-11 (404 "the model ... does not exist").
Su sucesor es el mismo modelo con fecha en el nombre. Al cambiarlo acá, los
entornos ya desplegados toman el nuevo con "Volver a activar los plugins"
(`main._modelos_de_maas_al_dia`).
"""

DEEPSEEK = "deepseek-v4.1-flash-1017"
