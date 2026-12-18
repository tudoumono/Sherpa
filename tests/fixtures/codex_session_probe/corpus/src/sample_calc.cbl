       IDENTIFICATION DIVISION.
       PROGRAM-ID. SAMPLE-CALC.
      * 架空の計算プログラム（試験用）
       PROCEDURE DIVISION.
           MOVE ZERO TO WK-TOTAL.
           PERFORM KEISAN-MAIN.
           STOP RUN.
       KEISAN-MAIN.
           ADD WK-PRICE TO WK-TOTAL.
