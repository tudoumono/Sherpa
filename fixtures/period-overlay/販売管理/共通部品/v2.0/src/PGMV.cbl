       IDENTIFICATION DIVISION.
       PROGRAM-ID. PGMV.
       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT V-OUT ASSIGN TO VOUT.
       DATA DIVISION.
       FILE SECTION.
       FD  V-OUT.
       01  V-REC               PIC X(80).
       PROCEDURE DIVISION.
           OPEN OUTPUT V-OUT.
           WRITE V-REC.
           CLOSE V-OUT.
           GOBACK.
