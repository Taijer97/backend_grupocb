-- Préstamos personales: reestructuración de deuda (aplazar, reprogramar, refinanciar y aplazamiento masivo).
-- Guarda lo necesario para poder deshacer cada operación. Solo agrega una columna; no cambia datos.
-- Se ejecuta una sola vez, con el usuario administrador de la base (gnsis_app no puede cambiar tablas).

ALTER TABLE ploan_restructuring ADD COLUMN detail TEXT NULL;
