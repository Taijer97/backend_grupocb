-- Pantalla 60 «Comisiones e Incentivos» (mismo id que GNSIS) y permisos por rol, copiados de Importar datos (40).
INSERT INTO userinterface (id_userinterface, id_parent, viewpath, name, glyph, position, visible)
SELECT 60, 1, '', 'Comisiones e Incentivos', 'mif-dollars', 9, 1
WHERE NOT EXISTS (SELECT 1 FROM userinterface WHERE id_userinterface = 60);

INSERT INTO permission (id_profile, id_userinterface, `view`, `add`, `edit`, `delete`)
SELECT p.id_profile, 60, p.`view`, p.`add`, p.`edit`, p.`delete`
FROM permission p
WHERE p.id_userinterface = 40
  AND NOT EXISTS (SELECT 1 FROM permission q WHERE q.id_userinterface = 60 AND q.id_profile = p.id_profile);
