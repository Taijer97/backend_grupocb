-- Contraseñas protegidas con scrypt: la columna se amplía de 32 a 255 caracteres. No cambia ningún dato.
-- OJO: el sistema anterior solo entiende el formato viejo (MD5). Aplícalo cuando ya no use esta misma base.
-- Después, para proteger de una vez a todos los usuarios (cada uno conserva su contraseña):
--   uv run python -m app.tools.upgrade_passwords            (solo muestra cuántos son)
--   uv run python -m app.tools.upgrade_passwords --aplicar
ALTER TABLE `employee` MODIFY `passwd` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL;
