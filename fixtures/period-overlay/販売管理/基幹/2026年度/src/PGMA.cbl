       IDENTIFICATION DIVISION.
       PROGRAM-ID. PGMA.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT A-OUT ASSIGN TO OUTA.
       DATA DIVISION.
       FILE SECTION.
       FD  A-OUT.
       01  A-REC               PIC X(80).
       WORKING-STORAGE SECTION.
       COPY CPYX.
       COPY CPYV.
       PROCEDURE DIVISION.
           OPEN OUTPUT A-OUT.
           CALL 'PGMC'.
           WRITE A-REC.
           CLOSE A-OUT.
           DISPLAY 'A 2026'.
           GOBACK.
