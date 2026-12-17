-- Solicitudes de eliminación (contratos) y de anulación (compras): un usuario la pide y
-- un administrador con permiso en «Registros eliminados» la aprueba o la rechaza.
-- Tabla nueva, solo del sistema nuevo: no modifica ninguna tabla existente.
CREATE TABLE IF NOT EXISTS `deletion_request` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `entity_type` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'credit | buy',
  `entity_id` int unsigned NOT NULL COMMENT 'id_credit o id_buy',
  `document` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'Contrato 001-000123, Factura F001-000045…',
  `party` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'Socio o proveedor',
  `amount` decimal(11,2) NOT NULL DEFAULT '0.00',
  `entity_date` date DEFAULT NULL,
  `reason` text COLLATE utf8mb4_unicode_ci NOT NULL,
  `status` varchar(10) COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'PENDING' COMMENT 'PENDING | APPROVED | REJECTED',
  `requested_by` int unsigned NOT NULL,
  `requested_by_name` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `requested_at` datetime NOT NULL,
  `decided_by` int unsigned DEFAULT NULL,
  `decided_by_name` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `decided_at` datetime DEFAULT NULL,
  `decision_note` text COLLATE utf8mb4_unicode_ci,
  PRIMARY KEY (`id`),
  KEY `deletion_request_status` (`status`, `requested_at`),
  KEY `deletion_request_entity` (`entity_type`, `entity_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Solicitudes de eliminación / anulación con aprobación';
