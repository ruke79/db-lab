package com.shardlab.web;

import com.shardlab.domain.Order;
import com.shardlab.repository.OrderRepository;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;

import java.util.List;

@RestController
@RequestMapping("/api/orders")
public class OrderController {

    private final OrderRepository orderRepository;

    public OrderController(OrderRepository orderRepository) {
        this.orderRepository = orderRepository;
    }

    @PostMapping
    public Order.CreateResult create(@RequestBody Order.CreateRequest request) {
        return orderRepository.insert(request);
    }

    @GetMapping("/{id}")
    public ResponseEntity<Order> getById(@PathVariable Long id, @RequestParam Long customerId) {
        return orderRepository.findById(customerId, id)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.notFound().build());
    }

    /**
     * 非シャードキー参照: order_id だけで引く（GSI、2 シャード）。
     * 静的セグメントの by-order-id は、Spring では {id} の変数パスより優先して一致する。
     */
    @GetMapping("/by-order-id/{orderId}")
    public ResponseEntity<Order> getByOrderId(@PathVariable Long orderId) {
        return orderRepository.findByOrderId(orderId)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.notFound().build());
    }

    /** 非シャードキー参照: status で引く（scatter-gather、全シャード）。 */
    @GetMapping("/by-status/{status}")
    public List<Order> getByStatus(@PathVariable String status,
                                   @RequestParam(defaultValue = "50") int limit) {
        return orderRepository.findByStatusScatter(status, limit);
    }

    @GetMapping("/customer/{customerId}")
    public List<Order> getByCustomer(@PathVariable Long customerId) {
        return orderRepository.findByCustomerId(customerId);
    }

    @GetMapping("/customer/{customerId}/shard")
    public ShardOf shardOf(@PathVariable Long customerId) {
        return new ShardOf(
                customerId,
                orderRepository.resolveShard(customerId),
                orderRepository.writeTargets(customerId));
    }

    /** writeShards は dual-write 区間なら 2 つ、そうでなければ 1 つ */
    public record ShardOf(Long customerId, String shardId, List<String> writeShards) {}
}
