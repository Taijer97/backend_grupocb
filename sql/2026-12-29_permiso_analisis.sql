-- Permiso propio para «Análisis de ventas» (pantalla 65). Antes se abría con «Ver» en Ventas.
-- Los roles que ya podían ver Ventas lo conservan; luego se cambia en Administración › Permisos.
-- visible = 0: no sale en el sistema anterior. Se puede ejecutar más de una vez sin duplicar nada.
INSERT INTO userinterface (id_userinterface, id_parent, viewpath, name, position, visible)
SELECT 65, 1, '', 'Análisis', -1, 0
WHERE NOT EXISTS (SELECT 1 FROM userinterface WHERE id_userinterface = 65);

INSERT INTO permission (id_profile, id_userinterface, `view`, `add`, `edit`, `delete`)
SELECT DISTINCT p.id_profile, 65, 1, 0, 0, 0
FROM permission p
WHERE p.id_userinterface = 13 AND p.`view` = 1
  AND NOT EXISTS (SELECT 1 FROM permission q WHERE q.id_userinterface = 65 AND q.id_profile = p.id_profile);
