-- Emisión electrónica: a qué empresa pertenece cada almacén, para emitir un comprobante por empresa.
-- Tabla nueva, solo del sistema nuevo: no modifica ninguna tabla existente. Va después de 2026-12-28_emision_electronica.sql.
-- La aplicación (cuenta gnsis_app) no puede crear tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).
CREATE TABLE IF NOT EXISTS `edoc_warehouse` (
  `id_location` int unsigned NOT NULL COMMENT 'org_location del almacén',
  `id_issuer` int unsigned NOT NULL,
  `upd_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `upd_time` datetime DEFAULT NULL,
  PRIMARY KEY (`id_location`),
  KEY `ix_edoc_warehouse_issuer` (`id_issuer`),
  CONSTRAINT `fk_edoc_warehouse_location` FOREIGN KEY (`id_location`) REFERENCES `org_location` (`id`),
  CONSTRAINT `fk_edoc_warehouse_issuer` FOREIGN KEY (`id_issuer`) REFERENCES `edoc_issuer` (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Los tres almacenes con empresa conocida. Los demás se asignan en Emisión electrónica › Configuración.
INSERT IGNORE INTO `edoc_warehouse` (`id_location`, `id_issuer`, `upd_by`, `upd_time`)
SELECT l.`id`, i.`id`, 'Carga inicial', NOW()
FROM `org_location` l
JOIN `edoc_issuer` i ON (l.`code` = 'ALMACEN CENTRAL' AND i.`ruc` = '20393948125')
                     OR (l.`code` = 'ALMACEN C&B' AND i.`ruc` = '20393601796')
                     OR (l.`code` = 'MULTISERVICIOS AC' AND i.`ruc` = '20608840169')
WHERE l.`warehouse_id` IS NOT NULL;
