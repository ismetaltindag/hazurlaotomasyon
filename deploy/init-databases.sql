-- Postgres'in ilk açılışında çalışır (pgdata boşken). `POSTGRES_DB` zaten
-- haz_expense'i açtı; ikinci işletmenin veritabanı burada.
--
-- Ayrı veritabanı, ayrı şema değil: Alembic her konteynerde kendi
-- veritabanını head'e çekiyor ve iki işletmenin tabloları isim olarak
-- çakışmıyor. Aynı veritabanında iki şema kullanmak search_path'e bağımlılık
-- getirirdi — bir sorguda unutulursa veri karışır.
CREATE DATABASE pietra_expense OWNER haz;
