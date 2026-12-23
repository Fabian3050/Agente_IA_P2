# Seguridad: configuración y validación
La rama de seguridad conserva el modelo de roles de RBAC.md. MS3 administra el ciclo
de vida del JWT: los tokens emitidos antes de la migración requieren nuevo inicio de
sesión. MS1/MS4 consultan MS3 antes de autorizar operaciones. No existe fallback
cuando MS3 no confirma la sesión.

## Despliegue
1. Respaldar PostgreSQL y RabbitMQ antes de actualizar volúmenes existentes. Trabajar
   primero en un entorno de prueba aislado; no eliminar volúmenes de producción.
2. Copiar .env.example a .env e introducir secretos independientes (por ejemplo,
   generados con `python -c "import secrets; print(secrets.token_urlsafe(48))"`).
   El archivo secrets/db_password.txt debe coincidir con la contraseña administradora
   real del volumen PostgreSQL. No almacenar ni compartir secretos en Git.
   Completar secrets/dspace_credentials.txt o variables DSPACE_*; el archivo de
   secreto debe existir si Compose lo monta.
3. En RabbitMQ existente, provisionar primero la cuenta administradora indicada por
   RABBITMQ_ADMIN_USER/PASSWORD mediante el procedimiento administrativo del broker.
   Las variables de inicio no reemplazan credenciales de un volumen ya inicializado.
   Los bootstrap de base y broker se ejecutan antes de los servicios.
4. Ejecutar `docker compose up -d --build` y verificar que ambos bootstrap terminaron
   con código cero. Solo el gateway está publicado en 127.0.0.1:5173. Ollama externo
   debe estar accesible desde MS2 sin exponerlo a Internet. La sesión se revoca
   al cerrar sesión o cambiar el rol, ORCID, vínculo DSpace o estado de la cuenta.
5. En producción usar APP_ENV=production, MOCK_OIDC_ENABLED=false, URI OIDC HTTPS,
   certificados de la institución y origen HTTPS. Con Compose >= 2.24.4:
   `docker compose -f docker-compose.yml -f docker-compose.override.yml -f docker-compose.tls.yml up -d --build`.
   Alternativamente, usar un proxy TLS institucional frente al gateway loopback.
   Las conexiones internas HTTP/AMQP usan credenciales direccionales en red privada;
   si los servicios se distribuyen entre hosts, se requiere TLS interno adicional.
6. Los archivos de evaluación se restringen a evaluation_files/ (configurable por
   EVALUATION_DIR). No usar esa ruta para secretos. El endpoint de clasificación
   sigue disponible a administradores, no directamente al público.

## Validación
Ejecutar suite completa: `python -m pytest -q tests`. Comprobar por separado en
Docker con base y broker reales: aislamiento de puertos; permisos entre servicios;
revocación de sesión y roles; cambio de estado y outbox en la misma transacción;
caída y recuperación de MS3; duplicación de event_id; prohibición de UPDATE,
DELETE y TRUNCATE en auditoría para la cuenta de aplicación. MS4 conserva
lectura limitada de tablas necesarias para métricas y coincidencias, sin escritura
en los esquemas ajenos. La auditoría global se consulta solo como administrador.
El acceso al administrador PostgreSQL y a los backups es responsabilidad operativa;
un administrador de infraestructura no está cubierto por la garantía INSERT-only.
