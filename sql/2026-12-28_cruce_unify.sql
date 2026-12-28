-- Cruce de los comprobantes importados de Unify con los productos vendidos: el contrato aparece como emitido y no se vuelve a emitir.
-- Tabla nueva, solo del sistema nuevo: no modifica ninguna tabla existente. Va después de 2026-12-28_comprobantes_unify.sql.
-- La aplicación (cuenta gnsis_app) no puede crear tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).
CREATE TABLE IF NOT EXISTS `edoc_external_line` (
  `id_external` int unsigned NOT NULL,
  `id_saledetail` int unsigned NOT NULL COMMENT 'saledetail',
  `rule` char(1) NOT NULL COMMENT 'S por número de serie, I por DNI e importe',
  `excluded` tinyint(1) NOT NULL DEFAULT 0 COMMENT '1 = una persona dijo que no corresponde',
  `upd_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `upd_time` datetime DEFAULT NULL,
  PRIMARY KEY (`id_external`,`id_saledetail`),
  KEY `ix_edoc_external_line_detail` (`id_saledetail`),
  CONSTRAINT `fk_edoc_external_line_doc` FOREIGN KEY (`id_external`) REFERENCES `edoc_external` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
