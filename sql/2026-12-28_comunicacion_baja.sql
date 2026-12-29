-- Baja de comprobantes electrónicos ante SUNAT: comunicación de baja (facturas y sus notas) y resumen diario (boletas y sus notas).
-- Tabla nueva, solo del sistema nuevo: no modifica ninguna tabla existente. Va después de 2026-12-28_notas_sobre_unify.sql.
-- La aplicación (cuenta gnsis_app) no puede crear tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).
CREATE TABLE IF NOT EXISTS `edoc_void` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_edoc` int unsigned NOT NULL COMMENT 'comprobante que se da de baja',
  `id_issuer` int unsigned NOT NULL,
  `environment` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL,
  `kind` char(2) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'RA comunicación de baja, RC resumen diario',
  `day` date NOT NULL COMMENT 'fecha en que se genera; forma parte de su número',
  `number` int unsigned NOT NULL,
  `reason` varchar(100) COLLATE utf8mb4_unicode_ci NOT NULL,
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'PENDIENTE, ENVIANDO, PROCESO, ACEPTADO, RECHAZADO, ERROR',
  `ticket` varchar(64) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'con él se consulta la respuesta de SUNAT',
  `sunat_code` varchar(8) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `sunat_message` text COLLATE utf8mb4_unicode_ci,
  `xml` mediumtext COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'XML firmado',
  `cdr` mediumtext COLLATE utf8mb4_unicode_ci COMMENT 'constancia de SUNAT',
  `sent_at` datetime DEFAULT NULL,
  `add_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `add_time` datetime NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_edoc_void_number` (`id_issuer`, `environment`, `kind`, `day`, `number`),
  KEY `ix_edoc_void_edoc` (`id_edoc`),
  KEY `ix_edoc_void_status` (`status`, `environment`),
  CONSTRAINT `fk_edoc_void_edoc` FOREIGN KEY (`id_edoc`) REFERENCES `edoc` (`id`) ON DELETE CASCADE,
  CONSTRAINT `fk_edoc_void_issuer` FOREIGN KEY (`id_issuer`) REFERENCES `edoc_issuer` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
