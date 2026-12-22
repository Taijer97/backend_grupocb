-- Rendición mensual de gastos por sede (Gastos › Rendiciones). Tabla nueva, solo del sistema nuevo:
-- no modifica ninguna tabla existente. Sin fila para una sede y mes = el mes está abierto.
CREATE TABLE IF NOT EXISTS `expense_period` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_store` int unsigned NOT NULL,
  `year` smallint NOT NULL,
  `month` tinyint NOT NULL,
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'ENVIADA, OBSERVADA, CERRADA',
  `amount` decimal(12,2) NOT NULL DEFAULT 0 COMMENT 'total rendido al enviar',
  `count` int NOT NULL DEFAULT 0,
  `sent_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `id_sent_by` int unsigned DEFAULT NULL COMMENT 'empleado que la envió (para avisarle)',
  `sent_time` datetime DEFAULT NULL,
  `observation` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `observed_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `observed_time` datetime DEFAULT NULL,
  `reimbursed_amount` decimal(12,2) DEFAULT NULL,
  `reimbursed_date` date DEFAULT NULL,
  `reimbursed_method` varchar(16) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `reimbursed_ref` varchar(64) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `closed_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `closed_time` datetime DEFAULT NULL,
  `note` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_expense_period` (`id_store`, `year`, `month`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Rendición mensual de gastos por sede';
