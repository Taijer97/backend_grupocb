-- Cuenta de MySQL con lo justo para la aplicación: leer y escribir datos de su base. No puede crear ni borrar tablas,
-- ver otras bases, leer archivos ni apagar el servidor.
--
-- 1) Ejecuta esto con tu cuenta de administrador de MySQL. Antes cambia ESCRIBE_AQUI_UNA_CLAVE_LARGA por una clave nueva
--    al azar (solo letras y números, para no tener que codificarla en la dirección). No guardes la clave en este archivo.
-- 2) En backend/.env cambia usuario y clave en DATABASE_URL: mysql+pymysql://gnsis_app:LA_CLAVE@SERVIDOR:PUERTO/BASE
-- 3) Reinicia la aplicación y comprueba que entra. La cuenta anterior queda solo para mantenimiento:
--    los archivos de esta carpeta (crear tablas, columnas) se siguen aplicando con ella.
--
-- En producción cambia el nombre de la base y desde dónde se conecta ('100.%' es la red Tailscale; si MySQL está en la
-- misma máquina que la aplicación, 'localhost').
CREATE USER 'gnsis_app'@'100.%' IDENTIFIED BY 'ESCRIBE_AQUI_UNA_CLAVE_LARGA' REQUIRE SSL;
GRANT SELECT, INSERT, UPDATE, DELETE ON `fenix_gnsis_coop_v3_dev`.* TO 'gnsis_app'@'100.%';
SHOW GRANTS FOR 'gnsis_app'@'100.%';
