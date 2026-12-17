-- Comisiones e Incentivos: porcentajes de comisión de los vendedores.
-- Tabla nueva, solo del sistema nuevo: no modifica ninguna tabla existente.
CREATE TABLE IF NOT EXISTS `commission_rule` (
  `id` int unsigned NOT NULL AUTO_INCREMENT,
  `id_agreement` int unsigned DEFAULT NULL COMMENT 'NULL = regla general',
  `rate` decimal(6,4) NOT NULL COMMENT '0.0300 = 3 %',
  `valid_from` date NOT NULL COMMENT 'rige desde',
  `note` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `upd_by` varchar(128) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `upd_time` datetime NOT NULL,
  PRIMARY KEY (`id`),
  KEY `ix_commission_rule_agreement` (`id_agreement`, `valid_from`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='Reglas de comisión del sistema nuevo';
