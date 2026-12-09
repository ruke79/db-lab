package com.shardlab.domain;

import java.math.BigDecimal;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.util.List;

public record Order(
        Long id,
        Long customerId,
        LocalDate orderDate,
        String region,
        BigDecimal amount,
        String status,
        LocalDateTime createdAt
) {
    /** クライアントが注文作成リクエストで送るボディ */
    public record CreateRequest(
            Long customerId,
            LocalDate orderDate,
            String region,
            BigDecimal amount,
            String status
    ) {}

    /**
     * 作成結果: どのシャードに保存されたかまで一緒に返す（学習の目的）。
     * replicatedTo は dual-write 区間で一緒に記録された副シャードの一覧。
     */
    public record CreateResult(Long id, String shardId,
                               List<String> replicatedTo,
                               List<String> pendingRepair,
                               String indexPending) {}
}
