-- Preferencias de cada usuario guardadas en el servidor (le siguen en cualquier equipo).
-- Por ahora: «pins» = apartados anclados en Inicio (lista JSON de rutas).
-- Tabla nueva, solo del sistema nuevo: no modifica ninguna tabla existente.
CREATE TABLE IF NOT EXISTS `user_preference` (
  `id_employee` int unsigned NOT NULL,
  `pref_key` varchar(32) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'pins, …',
  `value_json` text COLLATE utf8mb4_unicode_ci NOT NULL,
  `upd_time` datetime NOT NULL,
  PRIMARY KEY (`id_employee`, `pref_key`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Preferencias por usuario del sistema nuevo';
