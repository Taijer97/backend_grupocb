-- Notas de crédito y débito sobre los comprobantes importados de Unify.
-- Va después de 2026-12-28_notas_electronicas.sql y de 2026-12-28_comprobantes_unify.sql. Se ejecuta una sola vez.
-- Solo cambia dos tablas del sistema nuevo (`edoc` y `edoc_note`); no borra ni modifica datos.
-- La aplicación (cuenta gnsis_app) no puede cambiar tablas: ejecútalo con tu cuenta de administrador de MySQL,
-- con la base de datos del sistema seleccionada (USE nombre_de_la_base;).

-- Un comprobante de Unify puede no tener su venta en el sistema: su nota tampoco
ALTER TABLE `edoc` MODIFY `id_sale` int unsigned DEFAULT NULL;

-- La nota modifica un comprobante del sistema (id_ref) o uno importado (id_external)
ALTER TABLE `edoc_note`
  MODIFY `id_ref` int unsigned DEFAULT NULL COMMENT 'boleta o factura del sistema que modifica',
  ADD COLUMN `id_external` int unsigned DEFAULT NULL COMMENT 'o la importada de Unify que modifica' AFTER `id_ref`,
  ADD KEY `ix_edoc_note_external` (`id_external`),
  ADD CONSTRAINT `fk_edoc_note_external` FOREIGN KEY (`id_external`) REFERENCES `edoc_external` (`id`);
