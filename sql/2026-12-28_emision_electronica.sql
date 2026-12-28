-- Emisión electrónica directa a SUNAT: empresas emisoras, puntos de emisión (series por tienda) y comprobantes.
-- Tablas nuevas, solo del sistema nuevo: no modifica ninguna tabla existente.
-- La aplicación (cuenta gnsis_app) no puede crear tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).
-- Las empresas quedan en OFF: nada se emite hasta configurarlas en Emisión electrónica › Configuración.
CREATE TABLE IF NOT EXISTS `edoc_issuer` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `ruc` char(11) COLLATE utf8mb4_unicode_ci NOT NULL,
  `name` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'razón social',
  `trade_name` varchar(255) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `address` varchar(255) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'domicilio fiscal',
  `environment` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'OFF' COMMENT 'OFF, BETA (pruebas) o PRODUCCION',
  `upd_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `upd_time` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_edoc_issuer_ruc` (`ruc`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `edoc_point` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_issuer` int unsigned NOT NULL,
  `id_store` int unsigned NOT NULL,
  `establishment_code` char(4) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT '0000' COMMENT 'código de establecimiento en SUNAT',
  `address` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `ubigeo` char(6) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `igv_mode` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'GRAVADO o EXONERADO',
  `ticket_series` char(4) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'boletas: B001',
  `ticket_start` int unsigned NOT NULL DEFAULT 1 COMMENT 'primer número a usar',
  `invoice_series` char(4) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'facturas: F001',
  `invoice_start` int unsigned NOT NULL DEFAULT 1,
  `active` tinyint(1) NOT NULL DEFAULT 1,
  `upd_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `upd_time` datetime DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_edoc_point_ticket` (`id_issuer`, `ticket_series`),
  UNIQUE KEY `uq_edoc_point_invoice` (`id_issuer`, `invoice_series`),
  KEY `ix_edoc_point_store` (`id_store`),
  CONSTRAINT `fk_edoc_point_issuer` FOREIGN KEY (`id_issuer`) REFERENCES `edoc_issuer` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `edoc` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_issuer` int unsigned NOT NULL,
  `id_point` int unsigned NOT NULL,
  `id_store` int unsigned NOT NULL,
  `id_sale` int unsigned NOT NULL,
  `environment` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL,
  `kind` char(2) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '01 factura, 03 boleta',
  `series` char(4) COLLATE utf8mb4_unicode_ci NOT NULL,
  `number` int unsigned NOT NULL,
  `issued_at` datetime NOT NULL COMMENT 'hora de Perú',
  `client_doc_type` char(1) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT '1 DNI, 6 RUC, 0 sin documento',
  `client_doc` varchar(15) COLLATE utf8mb4_unicode_ci NOT NULL,
  `client_name` varchar(255) COLLATE utf8mb4_unicode_ci NOT NULL,
  `client_address` varchar(255) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `igv_mode` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL,
  `taxable` decimal(12,2) NOT NULL DEFAULT 0,
  `exempt` decimal(12,2) NOT NULL DEFAULT 0,
  `igv` decimal(12,2) NOT NULL DEFAULT 0,
  `total` decimal(12,2) NOT NULL,
  `items_json` mediumtext COLLATE utf8mb4_unicode_ci NOT NULL,
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'PENDIENTE, ENVIANDO, ACEPTADO, OBSERVADO, RECHAZADO, ERROR',
  `sunat_code` varchar(8) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `sunat_message` text COLLATE utf8mb4_unicode_ci,
  `digest` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'valor resumen impreso',
  `xml` mediumtext COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'XML firmado',
  `cdr` mediumtext COLLATE utf8mb4_unicode_ci COMMENT 'constancia de SUNAT',
  `attempts` int unsigned NOT NULL DEFAULT 0,
  `sent_at` datetime DEFAULT NULL,
  `add_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `add_time` datetime NOT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_edoc_number` (`id_issuer`, `environment`, `kind`, `series`, `number`),
  KEY `ix_edoc_sale` (`id_sale`),
  KEY `ix_edoc_status` (`status`, `environment`),
  KEY `ix_edoc_issued` (`issued_at`),
  CONSTRAINT `fk_edoc_issuer` FOREIGN KEY (`id_issuer`) REFERENCES `edoc_issuer` (`id`),
  CONSTRAINT `fk_edoc_point` FOREIGN KEY (`id_point`) REFERENCES `edoc_point` (`id`),
  CONSTRAINT `fk_edoc_sale` FOREIGN KEY (`id_sale`) REFERENCES `sale` (`id_sale`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Las empresas ya vinculadas a las tiendas en el sistema anterior
INSERT INTO `edoc_issuer` (`ruc`, `name`, `environment`)
SELECT l.`registration_number`, MAX(l.`legal_entity_name`), 'OFF'
FROM `tax_store_reporting_establishment_link` l
WHERE l.`terminated_at` IS NULL AND CHAR_LENGTH(l.`registration_number`) = 11
  AND NOT EXISTS (SELECT 1 FROM `edoc_issuer` i WHERE i.`ruc` = l.`registration_number` COLLATE utf8mb4_unicode_ci)
GROUP BY l.`registration_number`;
