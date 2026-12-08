/* =====================================================================
   SMART PARKING ITS — 03-create-app-login.sql  (chạy SAU 01 và 02)
   ===================================================================== */

USE master;
GO
IF NOT EXISTS (SELECT 1 FROM sys.server_principals WHERE name = N'parking_app_private')
    CREATE LOGIN parking_app_private WITH PASSWORD = N'DoiMatKhauNay_123!', CHECK_POLICY = ON;
GO

USE SmartParking_Private;
GO
IF NOT EXISTS (SELECT 1 FROM sys.database_principals WHERE name = N'parking_app_private')
    CREATE USER parking_app_private FOR LOGIN parking_app_private;
GO
ALTER ROLE db_datareader ADD MEMBER parking_app_private;
ALTER ROLE db_datawriter ADD MEMBER parking_app_private;
GO
PRINT N'Đã tạo login parking_app_private';
GO
