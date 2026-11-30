# Publicar una version del plugin

1. Sube a GitHub los archivos cambiados (ds_bridge.py, tools/, decky-plugin/...).
2. En GitHub: Releases -> Draft a new release -> Choose a tag, escribe `v0.1.1` (sube el numero cada vez) -> Publish release.
3. La accion "Release plugin" (pestana Actions) compila el plugin y adjunta `DS-Bridge-decky.zip` y su `.sha256`. Tarda unos minutos.
4. En la Deck: Decky -> DS Bridge -> Actualizaciones -> "Buscar actualizacion" -> "Instalar y reiniciar".

Seguridad: el plugin instala codigo que se ejecuta como root. Activa la verificacion en dos pasos en tu cuenta de GitHub y no publiques releases que no hayas revisado.
