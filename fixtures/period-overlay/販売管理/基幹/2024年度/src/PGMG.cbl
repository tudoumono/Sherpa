       IDENTIFICATION DIVISION.
       PROGRAM-ID. PGMG.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT SUM-IN ASSIGN TO SUMIN.
           SELECT WRK-IN ASSIGN TO WRKIN.
       DATA DIVISION.
       FILE SECTION.
       FD  SUM-IN.
       01  SUMI-REC            PIC X(80).
       FD  WRK-IN.
       01  WRKI-REC            PIC X(80).
       PROCEDURE DIVISION.
           OPEN INPUT SUM-IN WRK-IN.
           READ SUM-IN.
           READ WRK-IN.
           CLOSE SUM-IN WRK-IN.
           GOBACK.
