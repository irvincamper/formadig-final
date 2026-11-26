BEGIN;

CREATE TABLE public.solicitudes_citas_movil (
    id uuid PRIMARY KEY,
    usuario_id uuid NOT NULL REFERENCES public.perfiles(id),
    modulo text NOT NULL CHECK (modulo IN ('psicologia', 'dentista')),
    nombre text NOT NULL CHECK (char_length(btrim(nombre)) BETWEEN 2 AND 120),
    telefono text NOT NULL CHECK (telefono ~ '^[0-9]{10}$'),
    fecha_preferida date NOT NULL,
    estatus text NOT NULL DEFAULT 'pendiente' CHECK (estatus IN ('pendiente', 'aceptada', 'rechazada')),
    creado_en timestamptz NOT NULL
);

CREATE INDEX solicitudes_citas_movil_usuario_idx ON public.solicitudes_citas_movil (usuario_id, modulo, creado_en DESC, id);
CREATE INDEX solicitudes_citas_movil_modulo_idx ON public.solicitudes_citas_movil (modulo, creado_en DESC, id);

ALTER TABLE public.solicitudes_citas_movil ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.solicitudes_citas_movil FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON public.solicitudes_citas_movil TO authenticated;
GRANT SELECT, INSERT ON public.solicitudes_citas_movil TO service_role;

CREATE POLICY solicitudes_citas_movil_consulta ON public.solicitudes_citas_movil
FOR SELECT TO authenticated
USING (
    COALESCE((SELECT auth.jwt()->>'is_anonymous'), 'false') = 'false'
    AND (
        usuario_id = (SELECT auth.uid())
        OR (SELECT formadig_private.web_role()) = 'admin'
        OR (modulo = 'psicologia' AND (SELECT formadig_private.web_role()) = 'psicologo')
        OR (modulo = 'dentista' AND (SELECT formadig_private.web_role()) = 'dentista')
    )
);

COMMIT;
