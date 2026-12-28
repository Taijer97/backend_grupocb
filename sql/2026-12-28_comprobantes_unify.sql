-- Comprobantes emitidos en Unify (el sistema de facturación anterior), importados de su reporte en Excel. Solo de consulta.
-- Tabla nueva, solo del sistema nuevo: no modifica ninguna tabla existente. Va después de 2026-12-28_emision_electronica.sql.
-- La aplicación (cuenta gnsis_app) no puede crear tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).
CREATE TABLE IF NOT EXISTS `edoc_external` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_issuer` int unsigned NOT NULL,
  `kind` char(2) NOT NULL COMMENT '01 factura, 03 boleta, 07 nota de crédito, 08 nota de débito',
  `series` varchar(4) NOT NULL,
  `number` int unsigned NOT NULL,
  `issue_date` date NOT NULL,
  `client_doc_type` varchar(1) NOT NULL,
  `client_doc` varchar(15) NOT NULL,
  `client_name` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `taxable` decimal(12,2) NOT NULL DEFAULT 0,
  `exempt` decimal(12,2) NOT NULL DEFAULT 0,
  `igv` decimal(12,2) NOT NULL DEFAULT 0,
  `total` decimal(12,2) NOT NULL,
  `description` text COLLATE utf8mb4_unicode_ci COMMENT 'productos, con su serie o IMEI',
  `point` varchar(64) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'punto de venta en Unify',
  `ref` varchar(64) DEFAULT NULL COMMENT 'comprobante que modifica una nota',
  `add_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `add_time` datetime NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_edoc_external_number` (`id_issuer`,`kind`,`series`,`number`),
  KEY `ix_edoc_external_date` (`issue_date`),
  KEY `ix_edoc_external_client` (`client_doc`),
  CONSTRAINT `fk_edoc_external_issuer` FOREIGN KEY (`id_issuer`) REFERENCES `edoc_issuer` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
