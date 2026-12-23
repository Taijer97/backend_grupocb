-- Arqueo de caja chica: conteo del dinero, comparado con el saldo. Tabla nueva; no modifica ninguna existente.
-- Requiere 2026-12-22_caja_chica.sql.
CREATE TABLE IF NOT EXISTS `petty_cash_count` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_store` int unsigned NOT NULL,
  `status` varchar(16) COLLATE utf8mb4_unicode_ci NOT NULL COMMENT 'CUADRADO, PENDIENTE, AJUSTADO, MANTENIDO, REEMPLAZADO',
  `expected` decimal(12,2) NOT NULL COMMENT 'saldo del sistema al contar',
  `counted` decimal(12,2) NOT NULL COMMENT 'efectivo + digital',
  `difference` decimal(12,2) NOT NULL COMMENT 'positivo sobra, negativo falta',
  `digital` decimal(12,2) NOT NULL DEFAULT 0 COMMENT 'parte del fondo en Yape o cuenta',
  `detail` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL COMMENT 'JSON: billete o moneda y cantidad',
  `note` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `add_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `id_add_by` int unsigned DEFAULT NULL COMMENT 'empleado que contó (para avisarle)',
  `add_time` datetime NOT NULL,
  `decision_note` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `decided_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `decided_time` datetime DEFAULT NULL,
  `id_petty_cash_move` int unsigned DEFAULT NULL COMMENT 'ajuste que generó',
  PRIMARY KEY (`id`),
  KEY `ix_petty_cash_count_store` (`id_store`, `status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Arqueos de caja chica';
