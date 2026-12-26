-- Desarrollador › Auditoría: registro de quién hizo qué. Tabla nueva; no modifica ninguna existente.
-- La aplicación (cuenta gnsis_app) no puede crear tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).
CREATE TABLE IF NOT EXISTS `audit_log` (
  `id` bigint NOT NULL AUTO_INCREMENT,
  `at` datetime NOT NULL,
  `id_employee` int DEFAULT NULL,
  `user_name` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `kind` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'login, login_failed, add, edit, delete, download, denied, error',
  `module` varchar(48) COLLATE utf8mb4_unicode_ci NOT NULL,
  `title` varchar(160) COLLATE utf8mb4_unicode_ci NOT NULL,
  `method` varchar(8) COLLATE utf8mb4_unicode_ci NOT NULL,
  `path` varchar(200) COLLATE utf8mb4_unicode_ci NOT NULL,
  `status` smallint NOT NULL,
  `entity_id` int DEFAULT NULL,
  `ip` varchar(45) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `device` varchar(80) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `changes` mediumtext COLLATE utf8mb4_unicode_ci COMMENT 'JSON: campos antes y después',
  PRIMARY KEY (`id`),
  KEY `ix_audit_at` (`at`),
  KEY `ix_audit_employee` (`id_employee`, `at`),
  KEY `ix_audit_kind` (`kind`, `at`),
  KEY `ix_audit_module` (`module`, `at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Rol y pantallas del apartado (solo las ve el rol Desarrollador). visible = 0: no salen en el sistema anterior.
INSERT INTO profile (name) SELECT 'Desarrollador' WHERE NOT EXISTS (SELECT 1 FROM profile WHERE name = 'Desarrollador');
INSERT INTO userinterface (id_userinterface, id_parent, viewpath, name, position, visible)
SELECT 62, 1, '', 'Desarrollador', 11, 0 WHERE NOT EXISTS (SELECT 1 FROM userinterface WHERE id_userinterface = 62);
INSERT INTO userinterface (id_userinterface, id_parent, viewpath, name, position, visible)
SELECT 63, 62, '', 'Estado de apartados', 0, 0 WHERE NOT EXISTS (SELECT 1 FROM userinterface WHERE id_userinterface = 63);
INSERT INTO userinterface (id_userinterface, id_parent, viewpath, name, position, visible)
SELECT 64, 62, '', 'Auditoría', 1, 0 WHERE NOT EXISTS (SELECT 1 FROM userinterface WHERE id_userinterface = 64);
